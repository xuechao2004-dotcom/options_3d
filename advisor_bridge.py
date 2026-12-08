# -*- coding: utf-8 -*-
"""
投顾机会扫描 · 飞书消息卡片推送 · 定时任务调度（端口 8765，复用 options_bridge）

设计原则：
1. 只读取本地既有数据资产（surface_snapshots / data/ts / vix_snapshots / flow_bridge），
   不新增任何行情抓取口径，不修改现有金融计算逻辑。
2. 扫描结果中的每个字段都保留数据来源与时间戳；缺失时明确返回 None + 说明，不伪造数据。
3. 飞书 Webhook / Secret 只持久化在本机 feishu_config.json，不写入前端源码。
"""

import base64
import glob
import hashlib
import hmac
import json
import math
import os
import re
import threading
import time
import urllib.request
from datetime import datetime, date, timedelta
from typing import Any, Dict, List, Optional, Tuple

import requests
from fastapi import Body, FastAPI, Query
from fastapi.responses import JSONResponse

from review_engine import ARCHIVE_SLOTS, REVIEW_SLOT, ReviewEngine
from daily_digest import DailyDigestEngine
from core_common.svi_fit import fit_svi_slice, svi_iv as _svi_iv, greeks_b76 as _greeks_b76, svi_total_var as _svi_total_var

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "feishu_config.json")
PARAMS_PATH = os.path.join(BASE_DIR, "data", "advisor_params.json")
ADVISOR_PARAMS_VERSION = 1

# 投顾交易计划参数：全部可在投顾页面「⚙ 策略参数」中调整并持久化
DEFAULT_ADVISOR_PARAMS = {
    "version": ADVISOR_PARAMS_VERSION,
    "single_side": {
        "entry_buffer_pct": 0.3,      # 零Gamma进场区间半宽（%）
        "stop_buffer_pct": 0.5,       # 零Gamma止损缓冲（%）
        "target_mode": "wall_then_r", # wall / r_multiple / wall_then_r
        "target_r_multiple": 2.0,     # 目标 R 倍数
        "min_rr": 1.5,                # 最低盈亏比
        "max_entry_distance_pct": 5.0, # 现价距进场区间最大允许距离（%）
        "enable_neg_gamma": True,     # 是否对负Gamma生成单边计划
        "stale_minutes": 30,          # 行情超过该分钟数视为过期
    },
    "spread": {
        "entry_tolerance_pct": 0.05,      # 开仓价差容差（近月价的 %）
        "entry_tolerance_min_points": 1.0, # 最小容差（点）
        "target_mode": "p50",             # p50 / mean / one_sigma
        "target_percentile": 50.0,        # target_mode=p50 时使用
        "stop_mode": "percentile",        # percentile / zscore
        "stop_percentile": 5.0,           # 正套用低分位，反套自动镜像
        "stop_z": 3.0,                    # stop_mode=zscore 时使用
        "min_rr": 1.0,                    # 最低盈亏比
        "min_history_days": 30,           # 最低历史样本天数
        "min_leg_oi": 1000,               # 单腿最低持仓
        "max_leg_oi_rank": 8,             # 单腿持仓排名上限
        "min_leg_dte": 10,                # 单腿最小剩余到期日
    },
    "display": {
        "show_plan_in_card": True,
        "show_plan_in_review": True,
        "show_risk_warnings": True,
        "show_option_expression": False,
        "option_delta": 0.30,
    },
}


def _deep_merge(base: dict, patch: dict) -> dict:
    out = dict(base or {})
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out

try:
    from core_common import exchange_store as _exstore
    from core_common import trading_calendar as _cal
except Exception:  # pragma: no cover
    _exstore = None  # type: ignore
    _cal = None  # type: ignore

QUALITY_RMSE_LIMIT_BP = 250.0
QUALITY_IV_RANK_MIN_DAYS = 20
QUALITY_CACHE_TTL = 600.0

FEISHU_BOT_HOSTS = ("open.feishu.cn", "open.larksuite.com")
FEISHU_API_BASE = "https://open.feishu.cn/open-apis"

DEFAULT_TIMES = ["08:45", "15:15", "20:45"]

STRATEGY_META = {
    "neg_gamma": {
        "label": "⚡ 负Gamma踩踏突破",
        "short": "负Gamma踩踏",
        "color": "#F87171",
    },
    "vrp_sell": {
        "label": "🛡 高VRP减震收租",
        "short": "高VRP收租",
        "color": "#34D399",
    },
    "term_extreme": {
        "label": "🔄 结构极值月差",
        "short": "结构极值",
        "color": "#FBBF24",
    },
    "macro_resonance": {
        "label": "🌊 宏观资金共振",
        "short": "宏观共振",
        "color": "#4BC5F4",
    },
    "watch": {
        "label": "👀 观察名单",
        "short": "观察",
        "color": "#94A3B8",
    },
}

MACRO_FAVOR_SECTORS = {
    "复苏": ["有色金属", "能源化工", "黑色系"],
    "过热": ["贵金属", "能源化工"],
    "衰退": ["贵金属", "农副软商"],
    "滞胀": ["贵金属", "能源化工"],
    "数据暂缺": [],
}


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    if x is None or not math.isfinite(float(x)):
        return lo
    return max(lo, min(hi, float(x)))


def _safe_float(v: Any) -> Optional[float]:
    try:
        if v is None:
            return None
        f = float(v)
        return f if math.isfinite(f) else None
    except Exception:
        return None


def _fmt_px(v: Optional[float]) -> str:
    if v is None:
        return "--"
    return f"{v:,.2f}"


def _fmt_yi(v: Optional[float]) -> str:
    if v is None:
        return "--"
    return f"{v:+.2f}亿"


def _fmt_pct(v: Optional[float], digits: int = 2, signed: bool = True) -> str:
    if v is None:
        return "--"
    return f"{v:+.{digits}f}%" if signed else f"{v:.{digits}f}%"


def _fmt_stamp(v: Any) -> str:
    """把 20261207 / ISO 时间统一成人类可读的短时间戳"""
    s = str(v or "").strip()
    if not s:
        return "--"
    m = re.match(r"^(\d{4})(\d{2})(\d{2})$", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return s[:16]


def _mask_url(url: str) -> str:
    if not url:
        return ""
    tail = url.rstrip("/")[-6:]
    return f"https://open.feishu.cn/…/{'*' * 8}{tail}"


def _read_js_json(path: str) -> Optional[dict]:
    """读取 window.XXX = {...}; 形式的本地 JS 数据资产"""
    try:
        if not os.path.exists(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            txt = f.read()
        i = txt.find("{")
        j = txt.rfind("}")
        if i < 0 or j <= i:
            return None
        return json.loads(txt[i:j + 1])
    except Exception:
        return None


def _sign_feishu(secret: str) -> Tuple[str, str]:
    """飞书自定义机器人签名：HMAC-SHA256(key='timestamp\\nsecret', msg='')"""
    timestamp = str(int(time.time()))
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    sign = base64.b64encode(hmac_code).decode("utf-8")
    return timestamp, sign


class AdvisorEngine:
    """全市场共振机会扫描 + 飞书推送 + 定时调度"""

    def __init__(self, app: FastAPI, deps: dict):
        self.app = app
        self.deps = deps
        self.base_dir = deps.get("base_dir") or BASE_DIR
        self.snapshot_dir = deps.get("snapshot_dir") or os.path.join(self.base_dir, "surface_snapshots")
        self.vix_dir = deps.get("vix_dir") or os.path.join(self.base_dir, "vix_snapshots")
        self.symbol_meta: Dict[str, dict] = deps.get("symbol_meta") or {}
        self.ts_cache: dict = deps.get("ts_cache") or {}
        self.ts_lock = deps.get("ts_lock") or threading.RLock()
        self.is_trading_day_fn = deps.get("is_trading_day") or (lambda d: d.weekday() < 5)
        self.fetch_hv_fn = deps.get("fetch_hv")
        self.get_vix_status_fn = deps.get("get_vix_status")
        self.get_surface_fn = deps.get("get_surface")
        self.sector_map: Dict[str, str] = deps.get("sector_map") or {}

        self._scan_lock = threading.Lock()
        self._scan_cache: Tuple[float, Optional[dict]] = (0.0, None)
        self._flow_cache: Tuple[float, Optional[dict]] = (0.0, None)
        self._macro_cache: Tuple[float, Optional[dict], float] = (0.0, None, 0.0)
        self._vix_cache: Tuple[float, Optional[dict]] = (0.0, None)
        self._snap_cache: Dict[str, Tuple[float, Any]] = {}
        self._rmse_cache: Dict[Tuple[str, str], Tuple[float, Optional[float]]] = {}
        self._svi_cache: Dict[Tuple[str, str], Tuple[float, Optional[dict]]] = {}
        self._eod_days_cache: Dict[str, Tuple[Any, float, int]] = {}
        self._surface_index_cache: Tuple[Any, float, Dict[str, List[Tuple[str, str]]]] = (None, 0.0, {})
        self._snapshot_kind_cache: Dict[str, Tuple[float, Optional[str], Optional[str]]] = {}
        self._eod_status_cache: Tuple[float, Dict[str, str]] = (0.0, {})
        self._js_cache: Dict[str, Tuple[float, Any]] = {}
        self._last_hv_error = ""

        self._cfg_lock = threading.RLock()
        self.config = self._load_config()
        self.params = self._load_params()
        self._runs_lock = threading.Lock()
        self._fired_lock = threading.RLock()
        self._fired_path = os.path.join(self.base_dir, "data", "advisor_scheduler_state.json")
        self._fired: Dict[str, float] = self._load_fired_state()
        self._last_runs: List[dict] = []
        self._last_push: Optional[dict] = None
        self._push_lock = threading.Lock()
        self._stop_event = threading.Event()

        # 机会留档 / 盘后复盘引擎（独立 SQLite + 新浪期货分钟行情）
        self.review_engine = ReviewEngine(self)
        # 每日收盘数据长图推送（仓单 / 交割配对 / 资金流 / 情绪 / VIX / 四象限）
        self.daily_digest = DailyDigestEngine(self)

        self._sched_thread = threading.Thread(
            target=self._scheduler_loop, name="AdvisorFeishuScheduler", daemon=True
        )

        self._register_routes()
        self._sched_thread.start()

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------
    def _default_config(self) -> dict:
        return {
            "enabled": False,
            "webhook": "",
            "secret": "",
            "app_id": "",
            "app_secret": "",
            "times": list(DEFAULT_TIMES),
            "weekdays_only": True,
            "top_n": 5,
            # 每日机会推送形式：image = 9:16 客户版长图（默认），text = 飞书消息卡片
            "push_format": "image",
            # 每日收盘数据长图推送（独立于机会推送 / 复盘推送）
            "daily_push": {
                "enabled": True,
                "time": "18:45",
                "weekdays_only": True,
            },
        }

    def _load_config(self) -> dict:
        cfg = self._default_config()
        try:
            if os.path.exists(CONFIG_PATH):
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    cfg.update({k: v for k, v in raw.items() if k in cfg})
        except Exception as e:
            print(f"[投顾/飞书] 配置读取失败，使用默认值: {e}")
        return self._normalize_config(cfg)

    def _normalize_config(self, cfg: dict) -> dict:
        out = dict(self._default_config())
        out.update(cfg or {})
        out["enabled"] = bool(out.get("enabled"))
        out["weekdays_only"] = bool(out.get("weekdays_only", True))
        out["webhook"] = str(out.get("webhook") or "").strip()
        out["secret"] = str(out.get("secret") or "").strip()
        out["app_id"] = str(out.get("app_id") or "").strip()
        out["app_secret"] = str(out.get("app_secret") or "").strip()
        try:
            n = int(out.get("top_n") or 5)
        except Exception:
            n = 5
        out["top_n"] = max(3, min(10, n))
        fmt = str(out.get("push_format") or "image").strip().lower()
        out["push_format"] = fmt if fmt in ("image", "text") else "image"
        times_raw = out.get("times")
        if not isinstance(times_raw, list):
            times_raw = list(DEFAULT_TIMES)
        times, seen = [], set()
        for t in times_raw:
            ts = str(t or "").strip()
            m = re.match(r"^(\d{1,2}):(\d{2})$", ts)
            if not m:
                continue
            hh, mm = int(m.group(1)), int(m.group(2))
            if not (0 <= hh <= 23 and 0 <= mm <= 59):
                continue
            key = f"{hh:02d}:{mm:02d}"
            if key not in seen:
                seen.add(key)
                times.append(key)
        out["times"] = sorted(times)
        # 每日收盘数据推送配置归一化
        dp_raw = out.get("daily_push")
        if not isinstance(dp_raw, dict):
            dp_raw = {}
        dp_time = str(dp_raw.get("time") or "18:45").strip()
        m_dp = re.match(r"^(\d{1,2}):(\d{2})$", dp_time)
        if m_dp:
            hh_dp, mm_dp = int(m_dp.group(1)), int(m_dp.group(2))
            if not (0 <= hh_dp <= 23 and 0 <= mm_dp <= 59):
                dp_time = "18:45"
            else:
                dp_time = f"{hh_dp:02d}:{mm_dp:02d}"
        else:
            dp_time = "18:45"
        out["daily_push"] = {
            "enabled": bool(dp_raw.get("enabled", True)),
            "time": dp_time,
            "weekdays_only": bool(dp_raw.get("weekdays_only", True)),
        }
        return out

    def _save_config(self, cfg: dict):
        tmp = f"{CONFIG_PATH}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONFIG_PATH)

    # ------------------------------------------------------------------
    # 交易计划参数（投顾页面可调）
    # ------------------------------------------------------------------
    @staticmethod
    def _default_params() -> dict:
        return json.loads(json.dumps(DEFAULT_ADVISOR_PARAMS))

    def _load_params(self) -> dict:
        raw = {}
        try:
            if os.path.exists(PARAMS_PATH):
                with open(PARAMS_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    raw = data
        except Exception as e:
            print(f"[投顾/参数] 读取失败，使用默认值: {e}")
        return self._normalize_params(raw)

    @staticmethod
    def _clamp_num(value: Any, lo: float, hi: float, default: float) -> float:
        try:
            f = float(value)
            if not math.isfinite(f):
                return float(default)
            return max(lo, min(hi, f))
        except Exception:
            return float(default)

    def _normalize_params(self, raw: dict) -> dict:
        merged = _deep_merge(self._default_params(), raw or {})
        ss = merged.get("single_side") or {}
        sp = merged.get("spread") or {}
        dsp = merged.get("display") or {}

        ss_mode = str(ss.get("target_mode") or "wall_then_r")
        if ss_mode not in ("wall", "r_multiple", "wall_then_r"):
            ss_mode = "wall_then_r"
        sp_target_mode = str(sp.get("target_mode") or "p50")
        if sp_target_mode not in ("p50", "mean", "one_sigma"):
            sp_target_mode = "p50"
        sp_stop_mode = str(sp.get("stop_mode") or "percentile")
        if sp_stop_mode not in ("percentile", "zscore"):
            sp_stop_mode = "percentile"

        return {
            "version": ADVISOR_PARAMS_VERSION,
            "single_side": {
                "entry_buffer_pct": round(self._clamp_num(ss.get("entry_buffer_pct"), 0.0, 5.0, 0.3), 4),
                "stop_buffer_pct": round(self._clamp_num(ss.get("stop_buffer_pct"), 0.05, 10.0, 0.5), 4),
                "target_mode": ss_mode,
                "target_r_multiple": round(self._clamp_num(ss.get("target_r_multiple"), 0.5, 10.0, 2.0), 2),
                "min_rr": round(self._clamp_num(ss.get("min_rr"), 0.1, 10.0, 1.5), 2),
                "max_entry_distance_pct": round(
                    self._clamp_num(ss.get("max_entry_distance_pct"), 0.5, 50.0, 5.0), 2
                ),
                "enable_neg_gamma": bool(ss.get("enable_neg_gamma", True)),
                "stale_minutes": int(self._clamp_num(ss.get("stale_minutes"), 5, 240, 30)),
            },
            "spread": {
                "entry_tolerance_pct": round(self._clamp_num(sp.get("entry_tolerance_pct"), 0.0, 2.0, 0.05), 4),
                "entry_tolerance_min_points": round(
                    self._clamp_num(sp.get("entry_tolerance_min_points"), 0.0, 1000.0, 1.0), 3
                ),
                "target_mode": sp_target_mode,
                "target_percentile": round(self._clamp_num(sp.get("target_percentile"), 5.0, 95.0, 50.0), 1),
                "stop_mode": sp_stop_mode,
                "stop_percentile": round(self._clamp_num(sp.get("stop_percentile"), 1.0, 25.0, 5.0), 1),
                "stop_z": round(self._clamp_num(sp.get("stop_z"), 0.5, 5.0, 3.0), 2),
                "min_rr": round(self._clamp_num(sp.get("min_rr"), 0.1, 5.0, 1.0), 2),
                "min_history_days": int(self._clamp_num(sp.get("min_history_days"), 14, 250, 30)),
                "min_leg_oi": int(self._clamp_num(sp.get("min_leg_oi"), 0, 10_000_000, 1000)),
                "max_leg_oi_rank": int(self._clamp_num(sp.get("max_leg_oi_rank"), 1, 50, 8)),
                "min_leg_dte": int(self._clamp_num(sp.get("min_leg_dte"), 0, 60, 10)),
            },
            "display": {
                "show_plan_in_card": bool(dsp.get("show_plan_in_card", True)),
                "show_plan_in_review": bool(dsp.get("show_plan_in_review", True)),
                "show_risk_warnings": bool(dsp.get("show_risk_warnings", True)),
                "show_option_expression": bool(dsp.get("show_option_expression", False)),
                "option_delta": round(self._clamp_num(dsp.get("option_delta"), 0.05, 0.95, 0.30), 2),
            },
        }

    def _save_params(self, params: dict):
        folder = os.path.dirname(PARAMS_PATH)
        if folder:
            os.makedirs(folder, exist_ok=True)
        tmp = f"{PARAMS_PATH}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(params, f, ensure_ascii=False, indent=2)
        os.replace(tmp, PARAMS_PATH)

    def _public_params(self) -> dict:
        with self._cfg_lock:
            params = json.loads(json.dumps(self.params))
        return {
            "ok": True,
            "version": ADVISOR_PARAMS_VERSION,
            "params": params,
            "defaults": self._default_params(),
            "path": PARAMS_PATH,
        }

    def update_params(self, payload: dict) -> dict:
        with self._cfg_lock:
            merged = _deep_merge(self.params, payload or {})
            new_params = self._normalize_params(merged)
            self._save_params(new_params)
            self.params = new_params
        # 参数变化后下一次扫描必须重新计算
        self._scan_cache = (0.0, None)
        try:
            self._log_run("params", True, "交易计划参数已更新，扫描缓存已失效", 0)
        except Exception:
            pass
        return self._public_params()

    def _load_fired_state(self) -> Dict[str, float]:
        """持久化定时触发键，避免重启后 15:10 复盘/飞书推送重复执行"""
        try:
            if not os.path.exists(self._fired_path):
                return {}
            with open(self._fired_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            fired = raw.get("fired") if isinstance(raw, dict) else None
            if not isinstance(fired, dict):
                return {}
            cutoff = time.time() - 6 * 86400
            out = {}
            for k, v in fired.items():
                try:
                    ts = float(v)
                except Exception:
                    continue
                if ts >= cutoff:
                    out[str(k)] = ts
            return out
        except Exception:
            return {}

    def _save_fired_state(self):
        try:
            with self._fired_lock:
                data = dict(self._fired)
            folder = os.path.dirname(self._fired_path)
            if folder:
                os.makedirs(folder, exist_ok=True)
            tmp = f"{self._fired_path}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"fired": data}, f, ensure_ascii=False)
            os.replace(tmp, self._fired_path)
        except Exception as e:
            print(f"[投顾/调度] 触发状态写入失败: {e}")

    def _is_fired(self, key: str) -> bool:
        with self._fired_lock:
            return key in self._fired

    def _mark_fired(self, key: str):
        with self._fired_lock:
            self._fired[key] = time.time()
        self._save_fired_state()

    def _unmark_fired(self, key: str):
        with self._fired_lock:
            self._fired.pop(key, None)
        self._save_fired_state()

    def _cleanup_fired(self):
        cutoff = time.time() - 6 * 86400
        with self._fired_lock:
            if len(self._fired) <= 80:
                return
            self._fired = {k: v for k, v in self._fired.items() if v >= cutoff}
        self._save_fired_state()

    def _log_run(self, slot: str, ok: bool, message: str, count: int = 0,
                 ts: Optional[str] = None):
        item = {
            "ts": ts or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "slot": slot,
            "ok": bool(ok),
            "message": str(message or "")[:300],
            "count": int(count or 0),
        }
        with self._runs_lock:
            self._last_runs.append(item)
            self._last_runs = self._last_runs[-80:]
        return item

    def _safe_is_trading_day(self, d: date) -> bool:
        try:
            return bool(self.is_trading_day_fn(d))
        except Exception:
            return d.weekday() < 5

    def _next_td_local(self, d: date) -> date:
        cur = d + timedelta(days=1)
        for _ in range(30):
            if self._safe_is_trading_day(cur):
                return cur
            cur += timedelta(days=1)
        return cur

    def _public_config(self) -> dict:
        with self._cfg_lock:
            cfg = dict(self.config)
        return {
            "ok": True,
            "enabled": cfg["enabled"],
            "times": cfg["times"],
            "weekdays_only": cfg["weekdays_only"],
            "top_n": cfg["top_n"],
            "pushFormat": cfg["push_format"],
            "webhookSet": bool(cfg["webhook"]),
            "webhookMasked": _mask_url(cfg["webhook"]),
            "secretSet": bool(cfg["secret"]),
            "appIdSet": bool(cfg["app_id"]),
            "appSecretSet": bool(cfg["app_secret"]),
            "appIdMasked": (cfg["app_id"][:6] + "…") if cfg["app_id"] else "",
            "scheduler": self._scheduler_status(),
            "dailyPush": self.daily_digest.public_config(),
            "configPath": CONFIG_PATH,
        }

    def _scheduler_status(self) -> dict:
        with self._cfg_lock:
            cfg = dict(self.config)
        with self._runs_lock:
            last_runs = list(self._last_runs[-20:])
        review_status = {}
        try:
            review_status = self.review_engine.status()
        except Exception as e:
            review_status = {"error": str(e)[:160]}
        return {
            "alive": self._sched_thread.is_alive(),
            "enabled": cfg["enabled"],
            "times": cfg["times"],
            "weekdaysOnly": cfg["weekdays_only"],
            "nextRun": self._next_run(cfg) if cfg["enabled"] else None,
            "lastRuns": last_runs,
            "lastPush": self._last_push,
            "review": review_status,
            "serverTime": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    def _next_run(self, cfg: dict) -> Optional[str]:
        times = cfg.get("times") or []
        if not times:
            return None
        now = datetime.now()
        for offset in range(0, 9):
            d = now.date() + timedelta(days=offset)
            if not self._is_push_day(d, cfg):
                continue
            for ts in sorted(times):
                try:
                    hh, mm = [int(x) for x in ts.split(":")]
                except Exception:
                    continue
                dt = datetime(d.year, d.month, d.day, hh, mm)
                if dt > now:
                    return dt.strftime("%Y-%m-%d %H:%M")
        return None

    def _is_push_day(self, d: date, cfg: dict) -> bool:
        try:
            if not self.is_trading_day_fn(d):
                return False
        except Exception:
            if d.weekday() >= 5:
                return False
        if cfg.get("weekdays_only") and d.weekday() >= 5:
            return False
        return True

    def update_config(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            return {"ok": False, "error": "invalid_payload"}
        with self._cfg_lock:
            cur = dict(self.config)
            next_cfg = dict(cur)

            if "enabled" in payload:
                next_cfg["enabled"] = bool(payload.get("enabled"))
            if "weekdays_only" in payload:
                next_cfg["weekdays_only"] = bool(payload.get("weekdays_only"))
            if "top_n" in payload:
                next_cfg["top_n"] = payload.get("top_n")
            if "push_format" in payload:
                next_cfg["push_format"] = payload.get("push_format")
            if "times" in payload:
                next_cfg["times"] = payload.get("times")
            if isinstance(payload.get("daily_push"), dict):
                next_cfg["daily_push"] = {
                    **(cur.get("daily_push") or {}),
                    **payload.get("daily_push"),
                }

            # 敏感字段：空字符串 = 保持原值；clear_xxx = 显式清除
            for key in ("webhook", "secret", "app_id", "app_secret"):
                clear = bool(payload.get(f"clear_{key}"))
                val = payload.get(key)
                if clear:
                    next_cfg[key] = ""
                elif isinstance(val, str) and val.strip():
                    next_cfg[key] = val.strip()

            next_cfg = self._normalize_config(next_cfg)
            if next_cfg["enabled"] and not next_cfg["webhook"]:
                return {"ok": False, "error": "启用定时推送前请先配置 Webhook URL"}
            if next_cfg["webhook"] and not self._is_feishu_url(next_cfg["webhook"]):
                return {"ok": False, "error": "Webhook URL 需为 open.feishu.cn / open.larksuite.com 域名"}
            if next_cfg["enabled"] and not next_cfg["times"]:
                return {"ok": False, "error": "启用定时推送至少需要配置一个时间点"}
            if next_cfg["daily_push"]["enabled"] and not next_cfg["webhook"]:
                return {"ok": False, "error": "启用每日收盘数据推送前请先配置 Webhook URL"}

            try:
                self._save_config(next_cfg)
            except Exception as e:
                return {"ok": False, "error": f"配置写入失败: {e}"}
            self.config = next_cfg
            self._log_run("config", True, "配置已保存并热加载", 0)
        return self._public_config()

    @staticmethod
    def _is_feishu_url(url: str) -> bool:
        try:
            u = str(url or "").strip()
            if not u.startswith("https://"):
                return False
            host = u.split("://", 1)[1].split("/", 1)[0].lower()
            return any(host == h or host.endswith("." + h) for h in FEISHU_BOT_HOSTS)
        except Exception:
            return False

    # ------------------------------------------------------------------
    # 本地数据读取
    # ------------------------------------------------------------------
    def _read_ts_json(self, filename: str) -> Optional[dict]:
        path = os.path.join(self.base_dir, "data", "ts", filename)
        try:
            mtime = os.path.getmtime(path)
        except Exception:
            return None
        cached = self._js_cache.get(filename)
        if cached and abs(cached[0] - mtime) < 1e-6:
            return cached[1]
        data = _read_js_json(path)
        self._js_cache[filename] = (mtime, data)
        return data

    def _surface_index(self) -> Dict[str, List[Tuple[str, str]]]:
        """一次性建立曲面文件索引，避免每个品种重复遍历 2.7 万个历史文件。"""
        hist_root = os.path.join(self.base_dir, "surface_hist")
        try:
            snap_sig = os.path.getmtime(self.snapshot_dir)
        except OSError:
            snap_sig = 0.0
        try:
            hist_sig = os.path.getmtime(hist_root)
        except OSError:
            hist_sig = 0.0
        sig = (snap_sig, hist_sig)
        cached = self._surface_index_cache
        if cached and cached[0] == sig and (time.time() - cached[1]) < QUALITY_CACHE_TTL:
            return cached[2]

        out: Dict[str, Dict[str, str]] = {}
        try:
            for fn in os.listdir(self.snapshot_dir):
                if not fn.endswith(".json"):
                    continue
                m = re.match(r"^([A-Za-z0-9]+)_(\d{8})\.json$", fn)
                if not m:
                    continue
                sym, day = m.group(1).upper(), m.group(2)
                out.setdefault(sym, {}).setdefault(day, os.path.join(self.snapshot_dir, fn))
        except OSError:
            pass
        if os.path.isdir(hist_root):
            try:
                for day in os.listdir(hist_root):
                    if not (len(day) == 8 and day.isdigit()):
                        continue
                    dpath = os.path.join(hist_root, day)
                    try:
                        names = os.listdir(dpath)
                    except OSError:
                        continue
                    for fn in names:
                        if not fn.endswith(".json"):
                            continue
                        sym = fn[:-5].upper()
                        if not sym:
                            continue
                        out.setdefault(sym, {}).setdefault(day, os.path.join(dpath, fn))
            except OSError:
                pass
        index = {sym: sorted(days.items(), reverse=True) for sym, days in out.items()}
        self._surface_index_cache = (sig, time.time(), index)
        return index

    def _surface_file_list(self, sym: str) -> List[Tuple[str, str]]:
        """返回 [(YYYYMMDD, path)]，优先使用一次性索引。"""
        return self._surface_index().get(sym.upper(), [])

    def _snapshot_kind(self, path: str) -> Tuple[Optional[str], Optional[str]]:
        """读取快照头部判断 kind/savedAt；按 path+mtime 缓存，只读少量文件。"""
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return None, None
        cached = self._snapshot_kind_cache.get(path)
        if cached and abs(cached[0] - mtime) < 1e-6:
            return cached[1], cached[2]
        kind = None
        saved_at = None
        try:
            with open(path, "rb") as f:
                head = f.read(900).decode("utf-8", "replace")
            m = re.search(r'"kind"\s*:\s*"(eod_hist|eod|intraday)"', head)
            if m:
                kind = m.group(1)
            ms = re.search(r'"savedAt"\s*:\s*"([^"]+)"', head)
            if ms:
                saved_at = ms.group(1)
        except OSError:
            pass
        self._snapshot_kind_cache[path] = (mtime, kind, saved_at)
        return kind, saved_at

    def _load_snapshot(self, sym: str, skip_date: Optional[str] = None) -> Optional[dict]:
        files = self._surface_file_list(sym)
        if not files:
            return None
        today = datetime.now().strftime("%Y%m%d")
        for d, path in files:
            if d > today or (skip_date and d >= skip_date):
                continue
            try:
                mtime = os.path.getmtime(path)
            except Exception:
                continue
            cached = self._snap_cache.get(path)
            if cached and abs(cached[0] - mtime) < 1e-6:
                data = cached[1]
            else:
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    self._snap_cache[path] = (mtime, data)
                except Exception:
                    continue
            return {"date": d, "path": path, "data": data}
        return None

    def _hv_from_local_history(self, sym: str) -> Optional[dict]:
        hist = (self.ts_cache.get("history") or {}).get(sym.upper()) or {}
        if len(hist) < 12:
            return None
        dates = sorted(hist.keys())[-22:]
        closes = []
        for d in dates:
            c = _safe_float((hist[d] or {}).get("close"))
            if c and c > 0:
                closes.append(c)
        if len(closes) < 11:
            return None
        rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes)) if closes[i - 1] > 0]
        if len(rets) < 10:
            return None
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / max(1, len(rets) - 1)
        hv = math.sqrt(var) * math.sqrt(244)
        return {"hv20": round(hv, 4), "asOf": dates[-1], "source": "local_ts_history"}

    def _fetch_hv_map(self, symbols: List[str]) -> Dict[str, dict]:
        out: Dict[str, dict] = {}
        pending = []
        for sym in symbols:
            local = self._hv_from_local_history(sym)
            if local:
                out[sym] = local
            pending.append(sym)

        fn = self.fetch_hv_fn
        if not callable(fn):
            return out

        # 本地 HV 兜底；远程日K优先，但设置总时间预算，避免冷启动扫描被
        # 63 个品种的外部网络请求拖到数分钟。超时未返回的品种保留本地历史。
        pending.sort(key=lambda s: 0 if s not in out else 1)
        deadline = time.time() + 15.0
        lock = threading.Lock()

        def _one(sym: str):
            try:
                res = fn(sym)
                hv20 = _safe_float((res or {}).get("hv20"))
                if hv20 and hv20 > 0:
                    item = {
                        "hv20": round(hv20, 4),
                        "asOf": (res or {}).get("asOf") or "",
                        "source": "sina_daily_kline",
                    }
                    with lock:
                        out[sym] = item
            except Exception as e:
                with lock:
                    self._last_hv_error = str(e)[:120]

        from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FutTimeoutError
        pool = ThreadPoolExecutor(max_workers=5)
        try:
            futs = [pool.submit(_one, s) for s in pending]
            for _ in as_completed(futs, timeout=max(1.0, deadline - time.time())):
                pass
        except FutTimeoutError:
            self._last_hv_error = "远程 HV 超时，已使用本地历史兜底"
        except Exception as e:
            self._last_hv_error = str(e)[:120]
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return out

    def _load_analysis(self) -> dict:
        return self._read_ts_json("analysis.js") or {}

    def _load_wr(self) -> dict:
        return self._read_ts_json("wr.js") or {}

    # ------------------------------------------------------------------
    # 外部模块数据（8766 资金流 / 8767 宏观 / 8765 商品VIX）
    # ------------------------------------------------------------------
    def _read_flow_cache(self) -> Optional[dict]:
        """读取最近一份 flow_cache_{YYYYMMDD}.json，盘前/开盘初段作为上一交易日资金因子。"""
        try:
            files = sorted(glob.glob(os.path.join(self.base_dir, "flow_cache_*.json")))
            if not files:
                return None
            path = files[-1]
            with open(path, "r", encoding="utf-8") as f:
                local = json.load(f)
            sym_map: Dict[str, dict] = {}
            flows: Dict[str, float] = {}
            sector_flow: Dict[str, float] = {}
            for sym, sd in (local.get("symbols") or {}).items():
                s = str(sym).upper()
                price = _safe_float(sd.get("price"))
                prev = _safe_float(sd.get("prevSettle")) or price
                dep = 0.0
                for b in (sd.get("buckets") or {}).values():
                    if not b.get("approx"):
                        dep += _safe_float(b.get("depFlow")) or 0.0
                dep *= 2.0  # deposit2x 双边
                chg = ((price - prev) / prev * 100.0) if (price and prev) else 0.0
                sec = self.sector_map.get(s, "其他")
                sym_map[s] = {
                    "symbol": s,
                    "sector": sec,
                    "price": price,
                    "chgPct": round(chg, 2),
                    "netFlowYi": round(dep, 3),
                    "totalCapYi": None,
                }
                flows[s] = dep
                sector_flow[sec] = sector_flow.get(sec, 0.0) + dep
            ranked = sorted(flows.items(), key=lambda kv: kv[1], reverse=True)
            sec_ranked = sorted(sector_flow.items(), key=lambda kv: kv[1], reverse=True)
            return {
                "file": os.path.basename(path),
                "asOf": local.get("savedAt") or local.get("tradingDay"),
                "tradingDay": local.get("tradingDay"),
                "symbols": sym_map,
                "rank": {k: i + 1 for i, (k, _) in enumerate(ranked)},
                "sectorRank": {k: i + 1 for i, (k, _) in enumerate(sec_ranked)},
            }
        except Exception:
            return None

    def _fetch_flow(self) -> dict:
        now = time.time()
        if self._flow_cache[1] is not None and now - self._flow_cache[0] < 30:
            return self._flow_cache[1]
        result = {
            "ok": False,
            "source": "unavailable",
            "asOf": None,
            "symbols": {},
            "rank": {},
            "sectorRank": {},
            "sectors": [],
            "sentiment": {},
            "note": "",
        }
        try:
            url = ("http://127.0.0.1:8766/api/flow?granularity=5&metric=deposit2x"
                   "&session=full&includeApprox=false")
            r = requests.get(url, timeout=6)
            data = r.json()
            syms = data.get("symbols") or []
            map_ = {str(s.get("symbol", "")).upper(): s for s in syms if s.get("symbol")}
            ranked = sorted(syms, key=lambda s: _safe_float(s.get("netFlowYi")) or 0.0, reverse=True)
            rank = {str(s.get("symbol", "")).upper(): i + 1 for i, s in enumerate(ranked)}
            sectors = data.get("sectors") or []
            sec_sorted = sorted(sectors, key=lambda s: _safe_float(s.get("netFlowYi")) or 0.0, reverse=True)
            sector_rank = {s.get("sector"): i + 1 for i, s in enumerate(sec_sorted)}
            result.update({
                "ok": True,
                "source": "flow_bridge_8766",
                "asOf": data.get("lastPollTime") or data.get("tradingDay"),
                "tradingDay": data.get("tradingDay"),
                "symbols": map_,
                "rank": rank,
                "sectorRank": sector_rank,
                "sectors": sectors,
                "sentiment": data.get("sentiment") or {},
                "note": "全合约加权口径 · 仅真实ΔOI",
            })
            # 盘前/开盘初段真实 ΔOI 为空：回退上一交易日收盘资金缓存，避免资金因子全为 0
            zero_flow = bool(syms) and all(abs(_safe_float(s.get("netFlowYi")) or 0.0) < 1e-9 for s in syms)
            pre_open = str(data.get("marketStatus") or "").upper() in ("PRE_OPEN",)
            if pre_open or zero_flow:
                local = self._read_flow_cache()
                if local:
                    result.update({
                        "symbols": local["symbols"],
                        "rank": local["rank"],
                        "sectorRank": local["sectorRank"],
                        "asOf": local["asOf"],
                        "source": "flow_bridge_8766+prev_close_cache",
                        "note": f"盘前/开盘初段无真实ΔOI，资金因子回退上一交易日缓存（{local['file']}）",
                    })
        except Exception as e:
            local = self._read_flow_cache()
            if local:
                result.update({
                    "ok": True,
                    "source": "flow_cache_local",
                    "asOf": local["asOf"],
                    "tradingDay": local["tradingDay"],
                    "symbols": local["symbols"],
                    "rank": local["rank"],
                    "sectorRank": local["sectorRank"],
                    "sectors": [],
                    "note": f"8766 不可达，回退本地缓存（{local['file']}）: {str(e)[:80]}",
                })
            else:
                result["note"] = f"8766 不可达且本地缓存读取失败: {str(e)[:100]}"
        self._flow_cache = (now, result)
        return result

    def _fetch_macro(self) -> dict:
        now = time.time()
        cached = self._macro_cache[1]
        if cached is not None:
            ttl = self._macro_cache[2] if len(self._macro_cache) > 2 else 300
            if now - self._macro_cache[0] < ttl:
                return cached
        out = {"ok": False, "quadrant": "数据暂缺", "label": "宏观数据暂缺", "kpis": {}, "signals": [], "favorableSectors": []}
        try:
            r = requests.get("http://127.0.0.1:8767/api/macro/overview?compare=1M", timeout=15)
            data = r.json()
            kpis = data.get("kpis") or {}
            pmi = _safe_float(kpis.get("chinaPmi"))
            rate_label = str(kpis.get("rateRegimeLabel") or "")
            bull = ("牛" in rate_label) or (str(kpis.get("rateRegime") or "").startswith("BULL"))
            if pmi is None:
                quadrant = "数据暂缺"
            elif pmi >= 50 and bull:
                quadrant = "复苏"
            elif pmi >= 50 and not bull:
                quadrant = "过热"
            elif pmi < 50 and bull:
                quadrant = "衰退"
            else:
                quadrant = "滞胀"
            out.update({
                "ok": True,
                "quadrant": quadrant,
                "label": f"{quadrant} · PMI {pmi:.1f}" if pmi is not None else quadrant,
                "kpis": kpis,
                "signals": data.get("signals") or [],
                "favorableSectors": MACRO_FAVOR_SECTORS.get(quadrant, []),
                "asOf": data.get("asOf"),
                "source": data.get("source"),
            })
        except Exception as e:
            out["error"] = str(e)[:120]
        # 成功缓存 5 分钟；失败只缓存 30 秒，避免 8767 冷启动慢响应把宏观状态锁死
        self._macro_cache = (now, out, 300 if out.get("ok") else 30)
        return out

    def _fetch_vix(self) -> dict:
        now = time.time()
        if self._vix_cache[1] is not None and now - self._vix_cache[0] < 60:
            return self._vix_cache[1]
        out = {
            "ok": False, "cvix": None, "regime": "--", "deltaCvix": None,
            "symbols": {}, "sectorMap": {}, "coverage": "--", "asOf": None,
            "source": "unavailable",
        }
        try:
            if callable(self.get_vix_status_fn):
                p = self.get_vix_status_fn() or {}
                comps = p.get("components") or []
                if comps:
                    out.update({
                        "ok": True,
                        "cvix": _safe_float(p.get("cvix")),
                        "regime": p.get("regime") or "--",
                        "deltaCvix": _safe_float(p.get("deltaCvix")),
                        "coverage": p.get("coverage") or "--",
                        "asOf": p.get("timestamp") or p.get("serverTime"),
                        "source": "vix_scheduler_memory",
                    })
                    for c in comps:
                        sym = str(c.get("symbol") or "").upper()
                        if sym:
                            out["symbols"][sym] = {
                                "vix": _safe_float(c.get("vix")),
                                "deltaVix": _safe_float(c.get("deltaVix")) or 0.0,
                                "sector": c.get("sector") or "",
                                "name": c.get("name") or "",
                            }
                    for sec in (p.get("sectors") or []):
                        out["sectorMap"][sec.get("sector")] = {
                            "vix": _safe_float(sec.get("vix")),
                            "weightPct": _safe_float(sec.get("weightPct")),
                        }
        except Exception as e:
            out["error"] = str(e)[:100]

        if not out["ok"]:
            # 回退最新 vix_snapshots/YYYY-MM-DD.jsonl 最后一行
            try:
                files = sorted(glob.glob(os.path.join(self.vix_dir, "*.jsonl")))
                if files:
                    lines = [ln for ln in open(files[-1], "r", encoding="utf-8").read().splitlines() if ln.strip()]
                    if lines:
                        last = json.loads(lines[-1])
                        prev = json.loads(lines[-7]) if len(lines) >= 7 else (
                            json.loads(lines[-2]) if len(lines) >= 2 else {}
                        )
                        syms = last.get("symbolVixMap") or {}
                        prev_syms = prev.get("symbolVixMap") or {}
                        coverage = str(last.get("coverage") or "--")
                        try:
                            used, total = coverage.split("/", 1)
                            sample_sufficient = int(used) >= math.ceil(int(total) * 0.80)
                        except Exception:
                            sample_sufficient = False
                        if isinstance(last.get("sampleSufficient"), bool):
                            sample_sufficient = last["sampleSufficient"]
                        cvix_delta = _safe_float(last.get("deltaCvix")) if "deltaCvix" in last else 0.0
                        if "deltaCvix" not in last and _safe_float(last.get("cvix")) is not None and _safe_float(prev.get("cvix")) is not None:
                            cvix_delta = round((_safe_float(last.get("cvix")) or 0) - (_safe_float(prev.get("cvix")) or 0), 2)
                        cv = _safe_float(last.get("cvix"))
                        vix_regime = last.get("regime") or ("高波恐慌" if (cv or 0) >= 30 else
                                      "波动抬升" if (cv or 0) >= 22 else
                                      "温和常态" if (cv or 0) >= 15 else "低波压缩")
                        if not sample_sufficient:
                            cvix_delta = None
                            vix_regime = "样本不足"
                        out.update({
                            "ok": bool(syms),
                            "cvix": cv,
                            "regime": vix_regime,
                            "deltaCvix": cvix_delta,
                            "coverage": coverage,
                            "asOf": f"{os.path.basename(files[-1])} {last.get('ts')}",
                            "source": "vix_snapshot_file",
                            "symbols": {
                                k.upper(): {
                                    "vix": _safe_float(v),
                                    "deltaVix": round((_safe_float(v) or 0) - (_safe_float(prev_syms.get(k)) or _safe_float(v) or 0), 2),
                                    "sector": "",
                                }
                                for k, v in syms.items()
                            },
                        })
            except Exception as e:
                out["error"] = str(e)[:100]
        self._vix_cache = (now, out)
        return out

    # ------------------------------------------------------------------
    # 仓单 / 期限结构
    # ------------------------------------------------------------------
    def _warehouse_metric(self, sym: str) -> Optional[dict]:
        rows = []
        try:
            with self.ts_lock:
                rows = list((self.ts_cache.get("receipt") or {}).get(sym.upper()) or [])
        except Exception:
            rows = []
        if not rows:
            # 回退 wr.js
            wr = self._load_wr().get("p", {}).get(sym.upper()) or {}
            w = wr.get("w") or []
            c = wr.get("c") or []
            if w:
                return {
                    "q": _safe_float(w[-1]),
                    "chg": _safe_float(c[-1]) if c else None,
                    "z": None,
                    "alert": False,
                    "trend": "无z-score",
                    "asOf": (wr.get("d") or [None])[-1],
                    "source": "wr.js",
                }
            return None
        last = rows[-1]
        chs = [_safe_float(r.get("ch")) or 0.0 for r in rows[-14:]]
        cur_ch = _safe_float(last.get("ch")) or 0.0
        z = None
        if len(chs) >= 5:
            mean = sum(chs) / len(chs)
            var = sum((x - mean) ** 2 for x in chs) / len(chs)
            std = math.sqrt(var)
            if std > 1e-9:
                z = (cur_ch - mean) / std
        alert = bool(z is not None and abs(z) >= 1.5)
        trend = "累库加速" if (cur_ch > 0 and z is not None and z > 0.5) else \
                "去库加速" if (cur_ch < 0 and z is not None and z < -0.5) else "正常波动"
        return {
            "q": _safe_float(last.get("q")),
            "chg": cur_ch,
            "z": round(z, 2) if z is not None else None,
            "alert": alert,
            "trend": trend,
            "asOf": last.get("d"),
            "source": "data/ts/wr/receipt.jsonl",
        }

    def _latest_contract_map(self, sym: str) -> dict:
        """读取 snapshots.js 最新交易日的合约 OI/DTE，用于月差腿流动性校验。"""
        snap = self._read_ts_json("snapshots.js") or {}
        dates = snap.get("dates") or []
        if not dates:
            return {}
        rows = ((snap.get("snapshots") or {}).get(dates[-1]) or {}).get(sym.upper()) or []
        out = {}
        for r in rows:
            exp = str(r.get("exp") or "")
            if exp:
                out[exp] = r
        return out

    def _term_metric(self, sym: str, analysis: dict) -> Optional[dict]:
        prod = (analysis.get("products") or {}).get(sym.upper())
        if not prod:
            return None
        params = (self.params or {}).get("spread") or {}
        min_hist = int(params.get("min_history_days") or 30)
        min_oi = float(params.get("min_leg_oi") or 1000)
        max_rank = int(params.get("max_leg_oi_rank") or 8)
        min_dte = int(params.get("min_leg_dte") or 10)

        contract_map = self._latest_contract_map(sym)
        ranked = sorted(
            contract_map.values(),
            key=lambda r: _safe_float(r.get("oi")) or 0.0,
            reverse=True,
        )
        oi_rank = {str(r.get("exp")): i + 1 for i, r in enumerate(ranked)}

        candidates: List[dict] = []
        for h in (prod.get("hops") or []):
            pct = _safe_float(h.get("pct"))
            if pct is None:
                pct = _safe_float(h.get("pct0"))
            n = int(_safe_float(h.get("n")) or 0)
            if pct is None or n < min_hist:
                continue
            ea, eb = str(h.get("ea") or ""), str(h.get("eb") or "")
            if not ea or not eb:
                continue
            row_a = contract_map.get(ea) or {}
            row_b = contract_map.get(eb) or {}
            oi_a = _safe_float(h.get("oi_a"))
            oi_b = _safe_float(h.get("oi_b"))
            if oi_a is None:
                oi_a = _safe_float(row_a.get("oi"))
            if oi_b is None:
                oi_b = _safe_float(row_b.get("oi"))
            dte_a = _safe_float(h.get("dte_a"))
            dte_b = _safe_float(h.get("dte_b"))
            if dte_a is None:
                dte_a = _safe_float(row_a.get("dte"))
            if dte_b is None:
                dte_b = _safe_float(row_b.get("dte"))
            rank_a = oi_rank.get(ea)
            rank_b = oi_rank.get(eb)
            liquidity_ok = bool(
                oi_a is not None and oi_b is not None
                and oi_a >= min_oi and oi_b >= min_oi
                and (rank_a is None or rank_a <= max_rank)
                and (rank_b is None or rank_b <= max_rank)
                and (dte_a is None or dte_a >= min_dte)
                and (dte_b is None or dte_b >= min_dte)
            )
            candidates.append({
                "edge": abs(pct - 50.0),
                "near": ea,
                "far": eb,
                "spread": _safe_float(h.get("sp")),
                "d14": _safe_float(h.get("d14")),
                "pct": round(pct, 1),
                "pct0": _safe_float(h.get("pct0")),
                "z": _safe_float(h.get("z")),
                "n": n,
                "valid": bool(h.get("valid")),
                "tag": h.get("tag") or "",
                "p5": _safe_float(h.get("p5")),
                "p10": _safe_float(h.get("p10")),
                "p25": _safe_float(h.get("p25")),
                "p50": _safe_float(h.get("p50")),
                "p75": _safe_float(h.get("p75")),
                "p90": _safe_float(h.get("p90")),
                "p95": _safe_float(h.get("p95")),
                "mean": _safe_float(h.get("mean")),
                "std": _safe_float(h.get("std")),
                "pxNear": _safe_float(h.get("px_a")) or _safe_float(row_a.get("price")),
                "pxFar": _safe_float(h.get("px_b")) or _safe_float(row_b.get("price")),
                "oiNear": oi_a,
                "oiFar": oi_b,
                "dteNear": dte_a,
                "dteFar": dte_b,
                "oiRankNear": rank_a,
                "oiRankFar": rank_b,
                "liquidityOk": liquidity_ok,
            })

        if not candidates:
            return None

        liquid = [c for c in candidates if c.get("liquidityOk")]
        pool = liquid or candidates
        best = max(pool, key=lambda c: c.get("edge") or 0.0)
        best = dict(best)
        best["extreme"] = "low" if best["pct"] < 10 else ("high" if best["pct"] > 90 else None)
        best["nearCode"] = f"{sym.upper()}{best['near']}"
        best["farCode"] = f"{sym.upper()}{best['far']}"
        best["liquidityNote"] = "" if best.get("liquidityOk") else (
            f"腿流动性不足：{best['nearCode']} OI {best.get('oiNear') or '--'} / "
            f"{best['farCode']} OI {best.get('oiFar') or '--'}；"
            f"门槛 OI≥{int(min_oi)}、排名≤{max_rank}、DTE≥{min_dte}"
        )
        best["shape"] = prod.get("shape")
        best["ann"] = _safe_float(prod.get("ann"))
        signals = []
        for s in (prod.get("signals") or []):
            if s.get("state") == "active" and s.get("type") in ("hi", "lo", "flip"):
                signals.append({
                    "t": s.get("t"),
                    "type": s.get("type"),
                    "sev": s.get("sev"),
                    "since": s.get("since"),
                })
        best["signals"] = signals[:3]
        best["activeSignal"] = bool(signals)
        best["liquidCandidates"] = len(liquid)
        best["totalCandidates"] = len(candidates)
        return best

    # ------------------------------------------------------------------
    # 曲面指标
    # ------------------------------------------------------------------
    @staticmethod
    def _pick_main_expiry(expiries: List[dict]) -> Optional[dict]:
        """主力到期月：优先取 7~60 自然日内、期权总持仓最大的合约（与现货 Gamma/VRP 最相关）。

        旧口径直接取 is_main（按期货持仓识别），会把 P/RB/HC 等选到 130+ 天的远月，
        导致零Gamma/VRP 与现货脱节。窗口内无候选时退回原逻辑保证健壮性。
        """
        if not expiries:
            return None
        def _oi(e):
            return sum((_safe_float(s.get("callOI")) or 0) + (_safe_float(s.get("putOI")) or 0)
                       for s in (e.get("strikes") or []))
        def _dte(e):
            return _safe_float(e.get("dte"))
        window = [e for e in expiries if (_dte(e) is not None and 7 <= _dte(e) <= 60 and _oi(e) > 0)]
        if window:
            return max(window, key=_oi)
        for e in expiries:
            if e.get("is_main"):
                return e
        return max(expiries, key=_oi)

    @staticmethod
    def _atm_iv(expiry: dict) -> Optional[float]:
        F = _safe_float(expiry.get("forward"))
        if not F or F <= 0:
            return None
        strikes = expiry.get("strikes") or []
        if not strikes:
            return None
        near = min(strikes, key=lambda s: abs((_safe_float(s.get("strike")) or F) - F))
        ivs = [(_safe_float(near.get("callIv")), _safe_float(near.get("putIv")),
                _safe_float(near.get("iv")))]
        vals = []
        for s in strikes:
            if abs((_safe_float(s.get("strike")) or F) - F) <= 1e-9:
                for key in ("callIv", "putIv", "iv", "bidIv", "askIv"):
                    v = _safe_float(s.get(key))
                    if v and v > 0:
                        vals.append(v)
        if vals:
            return sum(vals) / len(vals)
        v = _safe_float(near.get("iv"))
        return v if v and v > 0 else None

    @staticmethod
    def _b76_delta(F: float, K: float, T: float, sigma: float, is_call: bool) -> Optional[float]:
        if not (F and K and T and sigma and F > 0 and K > 0 and T > 0 and sigma > 0):
            return None
        try:
            d1 = (math.log(F / K) + 0.5 * sigma * sigma * T) / (sigma * math.sqrt(T))
            cdf = 0.5 * (1.0 + math.erf(d1 / math.sqrt(2.0)))
            return cdf if is_call else cdf - 1.0
        except Exception:
            return None

    def _rr25(self, expiry: dict) -> Optional[float]:
        F = _safe_float(expiry.get("forward"))
        T = _safe_float(expiry.get("timeYears"))
        if not T:
            td = _safe_float(expiry.get("tradingDte"))
            T = (td / 244.0) if td else None
        if not (F and T):
            return None
        best_c, best_p = None, None
        for s in (expiry.get("strikes") or []):
            K = _safe_float(s.get("strike"))
            if not K:
                continue
            iv_c = _safe_float(s.get("callIv")) or _safe_float(s.get("iv"))
            iv_p = _safe_float(s.get("putIv")) or _safe_float(s.get("iv"))
            c_oi = _safe_float(s.get("callOI")) or 0.0
            p_oi = _safe_float(s.get("putOI")) or 0.0
            if iv_c and iv_c > 0 and c_oi > 0:
                dc = self._b76_delta(F, K, T, iv_c, True)
                if dc is not None:
                    dist = abs(dc - 0.25)
                    if best_c is None or dist < best_c[0]:
                        best_c = (dist, iv_c)
            if iv_p and iv_p > 0 and p_oi > 0:
                dp = self._b76_delta(F, K, T, iv_p, False)
                if dp is not None:
                    dist = abs(dp + 0.25)
                    if best_p is None or dist < best_p[0]:
                        best_p = (dist, iv_p)
        if best_c and best_p and best_c[0] <= 0.12 and best_p[0] <= 0.12:
            rr = best_c[1] - best_p[1]
            # 翼部流动性不足/异常定价时，25D RR 容易失真，超出 ±30 vol 点直接丢弃
            return round(rr, 4) if abs(rr) <= 0.30 else None
        return None

    def _gex_levels(self, expiry: dict, mult: float, r: float, svi: Optional[dict] = None) -> dict:
        """Put/Call Wall（OI 墙，与KPI一致）+ 零Gamma（与3D雷达一致）。

        审计 P0-1：旧零轴用「原始IV + 累计GEX 从最低行权价起第一个任意方向过零点」，
        会落到远端翼（AG 曾偏离现价 25.8%）。现与前端 analyzeRadar 对齐：
        SVI 拟合 IV → greeksB76 gamma → per-strike netGex=(callOI-putOI)·Γ·mult·F²·0.01/1e4，
        取离 F 最近的「负→正」过零点，且仅保留 F±15% 内的可信零轴（超出置 None）。
        """
        F = _safe_float(expiry.get("forward"))
        T = _safe_float(expiry.get("timeYears"))
        if not T:
            td = _safe_float(expiry.get("tradingDte"))
            T = (td / 244.0) if td else None
        strikes = expiry.get("strikes") or []
        put_wall, call_wall = None, None
        max_put, max_call = -1.0, -1.0
        for s in strikes:
            K = _safe_float(s.get("strike"))
            p_oi = _safe_float(s.get("putOI")) or 0.0
            c_oi = _safe_float(s.get("callOI")) or 0.0
            if K is not None and p_oi > max_put:
                max_put, put_wall = p_oi, K
            if K is not None and c_oi > max_call:
                max_call, call_wall = c_oi, K

        zero_gamma = None
        low_liq = True
        net_sum = 0.0
        if F and T and T > 0:
            if svi is None:
                try:
                    svi = fit_svi_slice(strikes, F, T)
                except Exception:
                    svi = None
            profile: List[Tuple[float, float]] = []
            for s in sorted(strikes, key=lambda x: _safe_float(x.get("strike")) or 0.0):
                K = _safe_float(s.get("strike"))
                c_oi = _safe_float(s.get("callOI")) or 0.0
                p_oi = _safe_float(s.get("putOI")) or 0.0
                if not K or (not c_oi and not p_oi):
                    continue
                if c_oi + p_oi >= 100:
                    low_liq = False
                if svi:
                    iv = _svi_iv(math.log(K / F), T, svi)
                else:
                    iv = _safe_float(s.get("iv")) or 0.0
                if not iv or iv <= 0:
                    continue
                try:
                    g = _greeks_b76(F, K, T, r, iv)
                    net = (c_oi - p_oi) * g["gamma"] * mult * F * F * 0.01 / 1e4
                except Exception:
                    continue
                profile.append((K, net))
                net_sum += net

            best_flip, best_dist = None, float("inf")
            seen_neg: Optional[Tuple[float, float]] = None
            for K, net in profile:
                if net <= 0:
                    seen_neg = (K, net)
                    continue
                if seen_neg and net > 0:
                    denom = net - seen_neg[1]
                    if abs(denom) <= 1e-6:
                        continue
                    f = seen_neg[0] + (0.0 - seen_neg[1]) / denom * (K - seen_neg[0])
                    if abs(f - F) / F <= 0.15:
                        dd = abs(f - F)
                        if dd < best_dist:
                            best_flip, best_dist = f, dd
            zero_gamma = best_flip

        if low_liq:
            status = "low_liq"
        elif zero_gamma is None:
            status = "no_zero"
        elif F >= zero_gamma:
            status = "calming"
        else:
            status = "crushing"
        return {
            "putWall": put_wall,
            "callWall": call_wall,
            "zeroGamma": round(zero_gamma, 2) if zero_gamma is not None else None,
            "netGexSign": "positive" if net_sum > 0 else ("negative" if net_sum < 0 else "unknown"),
            "gammaStatus": status,
            "lowLiq": low_liq,
        }

    # ------------------------------------------------------------------
    # 扫描主流程
    # ------------------------------------------------------------------
    def scan_market_opportunities(self, force: bool = False, symbols: Optional[List[str]] = None) -> dict:
        with self._scan_lock:
            if not force and self._scan_cache[1] is not None and time.time() - self._scan_cache[0] < 90:
                cached = dict(self._scan_cache[1])
                cached["cached"] = True
                return cached

            t0 = time.time()
            meta_map = self.symbol_meta or {}
            target = [s.upper() for s in (symbols or meta_map.keys())]
            target = [s for s in target if s in meta_map]
            if not target:
                target = list(meta_map.keys())

            flow = self._fetch_flow()
            macro = self._fetch_macro()
            vix = self._fetch_vix()
            analysis = self._load_analysis()
            flow_map = flow.get("symbols") or {}

            # 有曲面快照的品种才具备 IV/VRP/墙位计算能力
            snap_map: Dict[str, dict] = {}
            prev_snap_map: Dict[str, dict] = {}
            for sym in target:
                snap = self._load_snapshot(sym)
                if snap:
                    snap_map[sym] = snap
                    prev_snap_map[sym] = self._load_snapshot(sym, skip_date=snap["date"]) or {}

            hv_map = self._fetch_hv_map(list(snap_map.keys()))

            rows = []
            errors = []
            for sym in target:
                try:
                    item = self._build_opportunity(
                        sym, snap_map.get(sym), prev_snap_map.get(sym),
                        hv_map.get(sym), flow, flow_map.get(sym), macro, vix,
                        analysis,
                    )
                    if item:
                        rows.append(item)
                except Exception as e:
                    errors.append({"symbol": sym, "error": str(e)[:160]})

            rows.sort(key=lambda x: x.get("score") or 0.0, reverse=True)
            qualified = [r for r in rows if r.get("qualified")]
            low_conf = [r for r in rows if (r.get("quality") or {}).get("lowConfidence")]
            top = rows[:12]

            surface_dates = [s.get("data", {}).get("tradingDay") for s in snap_map.values() if s]
            surface_dates = [d for d in surface_dates if d]
            wh_dates = [((r.get("warehouse") or {}).get("asOf")) for r in rows]
            wh_dates = [d for d in wh_dates if d]
            payload = {
                "ok": True,
                "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "elapsedMs": int((time.time() - t0) * 1000),
                "cached": False,
                "paramsVersion": (self.params or {}).get("version"),
                "planParams": {
                    "singleSide": (self.params or {}).get("single_side"),
                    "spread": (self.params or {}).get("spread"),
                    "display": (self.params or {}).get("display"),
                },
                "macro": macro,
                "sentiment": flow.get("sentiment") or {},
                "vix": {
                    "ok": vix.get("ok"),
                    "cvix": vix.get("cvix"),
                    "regime": vix.get("regime"),
                    "delta": vix.get("deltaCvix"),
                    "coverage": vix.get("coverage"),
                    "asOf": vix.get("asOf"),
                    "source": vix.get("source"),
                },
                "flowMeta": {
                    "ok": flow.get("ok"),
                    "source": flow.get("source"),
                    "asOf": flow.get("asOf"),
                    "note": flow.get("note"),
                },
                "dataFreshness": {
                    "surfaceLatest": max(surface_dates) if surface_dates else None,
                    "flow": flow.get("asOf"),
                    "vix": vix.get("asOf"),
                    "macro": macro.get("asOf"),
                    "termStruct": (analysis.get("date") if analysis else None),
                    "warehouse": max(wh_dates) if wh_dates else None,
                },
                "stats": {
                    "scanned": len(rows),
                    "qualified": len(qualified),
                    "withSurface": len(snap_map),
                    "withFlow": sum(1 for r in rows if r.get("flowYi") is not None),
                    "surfaceCoverage": f"{len(snap_map)}/{len(target)}",
                    "byStrategy": {
                        k: sum(1 for r in rows if r.get("strategy") == k and r.get("qualified"))
                        for k in STRATEGY_META.keys()
                    },
                    "byFamily": {
                        k: sum(1 for r in rows if r.get("family") == k and r.get("qualified"))
                        for k in ("futures_spread", "option_directional", "option_range", "watch")
                    },
                    "errors": errors[:8],
                    "hvError": self._last_hv_error or None,
                    "quality": {
                        "lowConfidence": len(low_conf),
                        "total": len(rows),
                        "ivRankShort": sum(
                            1 for r in rows
                            if int((r.get("quality") or {}).get("ivRankDays") or 0) < QUALITY_IV_RANK_MIN_DAYS
                        ),
                        "rmseUnavailable": sum(
                            1 for r in rows
                            if (r.get("quality") or {}).get("surfaceRmseBp") is None
                        ),
                        "eodMissing": sum(
                            1 for r in rows
                            if (r.get("quality") or {}).get("eodSynced") is not True
                        ),
                        "rmseLimitBp": QUALITY_RMSE_LIMIT_BP,
                        "ivRankMinDays": QUALITY_IV_RANK_MIN_DAYS,
                    },
                },
                "opportunities": top,
            }
            self._scan_cache = (time.time(), payload)
            return payload

    # ------------------------------------------------------------------
    # Data Quality Gate：iv_rank_days / eod_synced / surface_rmse
    # ------------------------------------------------------------------
    def _surface_eod_days(self, sym: str) -> int:
        """统计该品种 EOD 曲面快照天数（用于 IV 分位样本充足度）。

        性能：surface_hist 目录本身即为 EOD 历史，直接按文件计数，
        不再逐文件读取 2.7 万个头部；只有实时归档快照才做 kind 判定。
        """
        files = self._surface_file_list(sym)
        key = (files[0][0] if files else None, len(files))
        cached = self._eod_days_cache.get(sym)
        if cached and cached[0] == key and time.time() - cached[1] < QUALITY_CACHE_TTL:
            return cached[2]
        hist_marker = f"{os.sep}surface_hist{os.sep}"
        count = 0
        for _, path in files:
            if hist_marker in path:
                count += 1
                continue
            kind, saved_at = self._snapshot_kind(path)
            if kind in ("eod", "eod_hist"):
                count += 1
                continue
            if kind is None and saved_at:
                try:
                    hh = int(saved_at.split(" ")[1].split(":")[0])
                    if hh >= 15:
                        count += 1
                except (IndexError, ValueError):
                    pass
        self._eod_days_cache[sym] = (key, time.time(), count)
        return count

    def _official_latest_dates(self) -> Dict[str, str]:
        if _exstore is None:
            return {}
        now = time.time()
        ts, cached = self._eod_status_cache
        if cached and now - ts < 60:
            return cached
        try:
            conn = _exstore.connect(readonly=True)
            try:
                latest = _exstore.latest_completed_dates(conn)
            finally:
                conn.close()
        except Exception:
            latest = {}
        self._eod_status_cache = (now, latest)
        return latest

    def _eod_synced(self, sym: str) -> Tuple[Optional[bool], Optional[str], str]:
        meta = self.symbol_meta.get(sym) or {}
        ex = str(meta.get("exchange") or "").upper()
        now = datetime.now()
        if _cal is not None:
            cur = _cal.get_trading_day(now)
            # EOD 期望日口径：归属交易日的 EOD 只在该交易日日盘收盘（16:30）之后才应存在。
            # 夜盘 21:00 起归属交易日已切到下一交易日，但该交易日尚未开盘/收盘，
            # 此时仍以上一交易日 EOD 作为期望值，避免夜盘/盘中误判 EOD 未同步。
            if now.date() > cur:
                expected = cur          # 周末/节假日回看：最近已收盘交易日的 EOD 应已齐
            elif now.date() == cur and now.time() >= datetime.strptime("16:30", "%H:%M").time():
                expected = cur          # 当日日盘已收盘，期望当日 EOD
            else:
                expected = _cal.prev_trading_day(cur)  # 交易日尚未收盘（含夜盘/盘中）
        else:
            expected = now.date()
        latest = self._official_latest_dates()
        if not latest:
            return None, None, expected.isoformat()
        last = latest.get(ex)
        if not last:
            return False, None, expected.isoformat()
        try:
            ok = last >= expected.isoformat()
        except TypeError:
            ok = False
        return ok, last, expected.isoformat()

    def _svi_for(self, snap: Optional[dict], expiry: Optional[dict]) -> Optional[dict]:
        """对到期月做统一 SVI 拟合（core_common.svi_fit，与前端 core.js 严格一致），带 mtime 缓存。

        返回 dict(a,b,rho,m,sigma,rmseBp,weighted,_n,_F,_T)；_n 为有效行权价点数。供
        _surface_rmse（质量门禁）与 _gex_levels（零Gamma）复用，避免同一到期月重复拟合。
        """
        if not snap or not expiry:
            return None
        F = _safe_float(expiry.get("forward"))
        T = _safe_float(expiry.get("timeYears"))
        if not T:
            td = _safe_float(expiry.get("tradingDte"))
            T = (td / 244.0) if td else None
        if not F or F <= 0 or not T or T <= 0:
            return None
        path = snap.get("path") or ""
        contract = str(expiry.get("contract") or "")
        try:
            mtime = os.path.getmtime(path) if path else 0.0
        except OSError:
            mtime = 0.0
        cached = self._svi_cache.get((path, contract))
        if cached and abs(cached[0] - mtime) < 1e-6:
            return cached[1]
        result = None
        try:
            svi = fit_svi_slice(expiry.get("strikes") or [], F, T)
            n_valid = 0
            for s in (expiry.get("strikes") or []):
                if not s:
                    continue
                K = _safe_float(s.get("strike"))
                iv = _safe_float(s.get("iv"))
                if K and K > 0 and iv is not None and 0.02 <= iv <= 2.5:
                    n_valid += 1
            svi["_n"] = n_valid
            svi["_F"] = F
            svi["_T"] = T
            result = svi
        except Exception:
            result = None
        self._svi_cache[(path, contract)] = (mtime, result)
        return result

    def _constant_maturity_iv(self, snap: Optional[dict], expiries: List[dict], target_dte: int = 30):
        """30D 恒定期限 ATM IV：对夹逼 target 的两个到期月做统一 SVI 拟合，ATM 总方差线性插值。

        与商品 VIX 的 30D 口径一致（自然日 dte 插值，T=dte/365）。审计 P0-3：替代「近月 ATM IV」，
        避免近月 DTE 每天变化导致 3 日 IV 与 20 日 HV 不可比。返回 (iv30, method)。
        """
        cands = []
        for e in expiries or []:
            dte = _safe_float(e.get("dte"))
            F = _safe_float(e.get("forward"))
            if dte is None or dte < 3 or not F:
                continue
            cands.append((dte, e))
        if not cands:
            return None, "none"
        cands.sort(key=lambda x: x[0])
        near = None
        nxt = None
        for dte, e in cands:
            if dte <= target_dte:
                near = (dte, e)
            elif nxt is None:
                nxt = (dte, e)

        def w_atm(e):
            svi = self._svi_for(snap, e)
            if not svi:
                return None
            try:
                return _svi_total_var(0.0, svi)
            except Exception:
                return None

        T30 = target_dte / 365.0
        if near and nxt:
            d1, e1 = near
            d2, e2 = nxt
            w1, w2 = w_atm(e1), w_atm(e2)
            if w1 is None or w2 is None:
                return None, "none"
            T1, T2 = d1 / 365.0, d2 / 365.0
            if T2 <= T1:
                return None, "none"
            var30 = (T1 * w1 * (T2 - T30) / (T2 - T1) + T2 * w2 * (T30 - T1) / (T2 - T1)) / T30
            method = "interp"
        else:
            d1, e1 = near or nxt
            w1 = w_atm(e1)
            if w1 is None:
                return None, "none"
            return math.sqrt(max(1e-8, w1 / (d1 / 365.0))), "clamped"
        if var30 <= 0:
            return None, method
        return math.sqrt(var30 / T30), method

    def _surface_rmse(self, sym: str, snap: Optional[dict], expiry: Optional[dict]) -> Optional[float]:
        """主力到期月统一 SVI 拟合的 IV RMSE（bp），与前端展示口径完全一致（审计 P0-2）。"""
        svi = self._svi_for(snap, expiry)
        if not svi:
            return None
        if (svi.get("_n") or 0) < 5:
            return None
        rmse = svi.get("rmseBp")
        return float(rmse) if rmse is not None else None

    def _quality_for(self, sym: str, snap: Optional[dict], main: Optional[dict]) -> dict:
        iv_days = self._surface_eod_days(sym)
        rmse = self._surface_rmse(sym, snap, main)
        eod_ok, eod_date, expected = self._eod_synced(sym)
        reasons: List[str] = []
        if iv_days < QUALITY_IV_RANK_MIN_DAYS:
            reasons.append(f"IV分位样本 {iv_days}日 < {QUALITY_IV_RANK_MIN_DAYS}日")
        if rmse is None:
            reasons.append("曲面 SVI RMSE 不可用")
        elif rmse > QUALITY_RMSE_LIMIT_BP:
            reasons.append(f"曲面 SVI RMSE {rmse:.0f}bp > {QUALITY_RMSE_LIMIT_BP:.0f}bp")
        if eod_ok is None:
            reasons.append("官方 EOD 状态不可用")
        elif not eod_ok:
            reasons.append(f"官方 EOD 未同步（期望 {expected}）")
        if iv_days < QUALITY_IV_RANK_MIN_DAYS:
            label = "数据积攒中"
        elif reasons:
            label = "低置信"
        else:
            label = "正常"
        return {
            "ivRankDays": iv_days,
            "eodSynced": eod_ok,
            "eodDate": eod_date,
            "eodExpected": expected,
            "surfaceRmseBp": rmse,
            "rmseLimitBp": QUALITY_RMSE_LIMIT_BP,
            "lowConfidence": bool(reasons),
            "label": label,
            "reasons": reasons,
        }

    # ------------------------------------------------------------------
    # 交易计划（套利价差 / 单边 GEX / 区间收租）
    # ------------------------------------------------------------------
    @staticmethod
    def _round_level(v: Optional[float]) -> Optional[float]:
        if v is None:
            return None
        return round(float(v), 2)

    @staticmethod
    def _level_at_pct(term: dict, pct: float) -> Optional[float]:
        """从 analysis.js 的 P5/P10/.../P95 线性插值任意分位。"""
        pairs = [
            (5.0, _safe_float(term.get("p5"))),
            (10.0, _safe_float(term.get("p10"))),
            (25.0, _safe_float(term.get("p25"))),
            (50.0, _safe_float(term.get("p50"))),
            (75.0, _safe_float(term.get("p75"))),
            (90.0, _safe_float(term.get("p90"))),
            (95.0, _safe_float(term.get("p95"))),
        ]
        pairs = [(p, v) for p, v in pairs if v is not None]
        if not pairs:
            return None
        pct = max(0.0, min(100.0, float(pct)))
        if pct <= pairs[0][0]:
            return pairs[0][1]
        if pct >= pairs[-1][0]:
            return pairs[-1][1]
        for i in range(1, len(pairs)):
            p0, v0 = pairs[i - 1]
            p1, v1 = pairs[i]
            if pct <= p1:
                if p1 == p0:
                    return v1
                return round(v0 + (v1 - v0) * (pct - p0) / (p1 - p0), 4)
        return pairs[-1][1]

    def _build_spread_plan(self, term: dict, direction: str,
                           params: dict, legs: List[dict]) -> dict:
        sp = _safe_float(term.get("spread"))
        p5 = _safe_float(term.get("p5"))
        p10 = _safe_float(term.get("p10"))
        p25 = _safe_float(term.get("p25"))
        p50 = _safe_float(term.get("p50"))
        p75 = _safe_float(term.get("p75"))
        p90 = _safe_float(term.get("p90"))
        p95 = _safe_float(term.get("p95"))
        mean = _safe_float(term.get("mean"))
        std = _safe_float(term.get("std"))
        pct = _safe_float(term.get("pct"))
        z = _safe_float(term.get("z"))
        n = int(_safe_float(term.get("n")) or 0)
        min_hist = int(params.get("min_history_days") or 30)
        min_rr = float(params.get("min_rr") or 1.0)
        warnings: List[str] = []

        if not term.get("liquidityOk"):
            warnings.append(term.get("liquidityNote") or "月差腿流动性不足，暂不可执行")
        if n and n < min_hist:
            warnings.append(f"月差历史样本 {n} 日 < 最低 {min_hist} 日，分位参考性不足")

        target_mode = str(params.get("target_mode") or "p50")
        target_pct = float(params.get("target_percentile") or 50.0)
        if target_mode == "mean":
            target = mean
        elif target_mode == "one_sigma":
            target = (mean + std) if direction == "SPREAD_LONG" else (mean - std)
        else:
            target = self._level_at_pct(term, target_pct)
        stop_mode = str(params.get("stop_mode") or "percentile")
        stop_pct_cfg = float(params.get("stop_percentile") or 5.0)
        if stop_mode == "zscore":
            if mean is not None and std is not None:
                stop_z = float(params.get("stop_z") or 3.0)
                stop = mean - stop_z * std if direction == "SPREAD_LONG" else mean + stop_z * std
            else:
                stop = None
        else:
            stop_pct = stop_pct_cfg if direction == "SPREAD_LONG" else (100.0 - stop_pct_cfg)
            stop = self._level_at_pct(term, stop_pct)

        # 历史分位止损可能已经位于开仓价差内侧（例如在 96% 分位做反套），
        # 此时必须外推到开仓价差之外，否则计划方向不成立。
        cushion = max(
            float(params.get("entry_tolerance_min_points") or 0.0),
            (std or 0.0) * 0.25,
            abs(sp or 0.0) * 0.002,
        )
        stop_adjusted = False
        if sp is not None:
            if stop is None:
                stop = sp - cushion if direction == "SPREAD_LONG" else sp + cushion
                stop_adjusted = True
            elif direction == "SPREAD_LONG" and stop >= sp:
                stop = sp - cushion
                stop_adjusted = True
            elif direction == "SPREAD_SHORT" and stop <= sp:
                stop = sp + cushion
                stop_adjusted = True

        near_px = _safe_float(term.get("pxNear")) or 0.0
        tol_pct = float(params.get("entry_tolerance_pct") or 0.0) / 100.0
        tol_min = float(params.get("entry_tolerance_min_points") or 0.0)
        tol = max(tol_min, abs(near_px) * tol_pct)
        if sp is None:
            entry_zone = [None, None]
        else:
            entry_zone = [round(sp - tol, 4), round(sp + tol, 4)]

        status = "ready"
        if sp is None or target is None or stop is None:
            status = "insufficient"
        elif not term.get("liquidityOk"):
            status = "illiquid"
        elif n and n < min_hist:
            status = "insufficient_history"

        rr = None
        if sp is not None and target is not None and stop is not None:
            risk = abs(sp - stop)
            reward = abs(target - sp)
            if risk > 1e-9:
                rr = round(reward / risk, 2)
            # 目标/止损必须位于正确方向
            if direction == "SPREAD_LONG" and (target <= sp or stop >= sp):
                status = "invalid"
                warnings.append("正套目标/止损方向不成立（需止盈高于开仓价差、止损低于开仓价差）")
            if direction == "SPREAD_SHORT" and (target >= sp or stop <= sp):
                status = "invalid"
                warnings.append("反套目标/止损方向不成立（需止盈低于开仓价差、止损高于开仓价差）")

        if status == "ready" and rr is not None and rr < min_rr:
            status = "watch"
            warnings.append(f"盈亏比 {rr:.2f} < 最低要求 {min_rr:.2f}，建议等待更好价差")
        if status == "ready":
            warnings.append("期货跨期需同时成交两腿，注意腿差、滑点与保证金占用")
            warnings.append("止损/止盈为历史分位统计参考，极端行情可能跳空穿越")
        if near_px and sp is not None and target is not None and stop is not None:
            risk_pct = abs(sp - stop) / abs(near_px) * 100.0
            reward_pct = abs(target - sp) / abs(near_px) * 100.0
            if risk_pct > 2.0:
                warnings.append(f"价差止损距离近月价 {risk_pct:.2f}%，单笔风险偏大，注意仓位")
            if reward_pct > 5.0:
                warnings.append(f"价差止盈距离近月价 {reward_pct:.2f}%，建议分批止盈或复核目标分位")

        return {
            "family": "futures_spread",
            "familyLabel": "期货跨期套利",
            "planType": "spread",
            "direction": direction,
            "legs": legs,
            "entry": {
                "type": "spread",
                "ref": self._round_level(sp),
                "zone": [self._round_level(entry_zone[0]), self._round_level(entry_zone[1])],
                "basis": "当前近月−远月价差 ± 容差",
            },
            "target": {
                "type": "spread",
                "value": self._round_level(target),
                "basis": (
                    "历史均值" if target_mode == "mean"
                    else ("历史均值 ± 1σ" if target_mode == "one_sigma" else f"历史 P{target_pct:g}")
                ),
            },
            "stop": {
                "type": "spread",
                "value": self._round_level(stop),
                "basis": (
                    ((f"历史 P{stop_pct:g}")
                     + (" + 缓冲" if stop_adjusted else ""))
                    if stop_mode == "percentile"
                    else (f"历史均值 ± {params.get('stop_z') or 3.0}σ" + (" + 缓冲" if stop_adjusted else ""))
                ),
            },
            "rr": rr,
            "status": status,
            "levels": {
                "p5": p5, "p10": p10, "p25": p25, "p50": p50, "p75": p75,
                "p90": p90, "p95": p95, "mean": mean, "std": std, "pct": pct, "z": z,
            },
            "liquidity": {
                "ok": bool(term.get("liquidityOk")),
                "note": term.get("liquidityNote") or "",
                "oiNear": term.get("oiNear"), "oiFar": term.get("oiFar"),
                "dteNear": term.get("dteNear"), "dteFar": term.get("dteFar"),
            },
            "warnings": warnings,
        }

    def _build_gex_plan(self, strategy: str, direction: str, price: Optional[float],
                        walls: dict, params: dict, underlying: str,
                        data_asof: Optional[dict] = None) -> dict:
        zero = _safe_float(walls.get("zeroGamma"))
        put_wall = _safe_float(walls.get("putWall"))
        call_wall = _safe_float(walls.get("callWall"))
        entry_buffer = float(params.get("entry_buffer_pct") or 0.0) / 100.0
        stop_buffer = float(params.get("stop_buffer_pct") or 0.0) / 100.0
        target_r = float(params.get("target_r_multiple") or 2.0)
        target_mode = str(params.get("target_mode") or "wall_then_r")
        min_rr = float(params.get("min_rr") or 1.5)
        stale_minutes = int(params.get("stale_minutes") or 30)
        warnings: List[str] = []

        if zero is None or price is None:
            return {
                "family": "option_directional",
                "familyLabel": "方向性机会",
                "planType": "gex",
                "direction": direction,
                "underlying": underlying,
                "entry": {"type": "price", "zone": [None, None], "basis": "GEX 零轴"},
                "target": {"type": "price", "value": None, "basis": "--"},
                "stop": {"type": "price", "value": None, "basis": "--"},
                "rr": None,
                "status": "insufficient",
                "gex": {"zeroGamma": zero, "putWall": put_wall, "callWall": call_wall,
                        "gammaZone": ("negative" if price is not None and zero is not None and price < zero else "positive")},
                "warnings": ["零Gamma未形成有效过零点或现价缺失，无法生成 GEX 计划"],
            }

        entry_mid = zero
        entry_low = zero * (1.0 - entry_buffer)
        entry_high = zero * (1.0 + entry_buffer)
        stop = zero * (1.0 - stop_buffer) if direction == "LONG" else zero * (1.0 + stop_buffer)
        target_wall = call_wall if direction == "LONG" else put_wall
        if direction == "LONG" and target_wall is not None and target_wall <= entry_high:
            target_wall = None
        if direction == "SHORT" and target_wall is not None and target_wall >= entry_low:
            target_wall = None
        target_r_val = entry_mid + target_r * (entry_mid - stop) if direction == "LONG" \
            else entry_mid - target_r * (stop - entry_mid)

        if strategy == "neg_gamma":
            # 破位单边：在零Gamma下方按现价入场，站回零Gamma上方则失效
            entry_mid = price
            entry_low = price * (1.0 - entry_buffer)
            entry_high = min(price * (1.0 + entry_buffer), zero) if zero > price else price * (1.0 + entry_buffer)
            stop = zero * (1.0 + stop_buffer)
            target_wall = put_wall if (put_wall is not None and put_wall < entry_low) else None
            target_r_val = entry_mid - target_r * (stop - entry_mid)
            warnings.append("负Gamma破位失败/重新站上零Gamma时，计划失效，注意空头回补挤压")

        if target_mode == "wall":
            target = target_wall
        elif target_mode == "r_multiple":
            target = target_r_val
        else:
            target = target_wall if target_wall is not None else target_r_val

        rr = None
        if target is not None and stop is not None:
            risk = abs(entry_mid - stop)
            reward = abs(target - entry_mid)
            if risk > 1e-9:
                rr = round(reward / risk, 2)
        if target is None or stop is None:
            status = "insufficient"
        elif rr is not None and rr < min_rr:
            status = "watch"
            warnings.append(f"盈亏比 {rr:.2f} < 最低要求 {min_rr:.2f}，建议等待更好位置")
        else:
            status = "ready"

        if price and target is not None and stop is not None:
            target_dist = abs(target - price) / price * 100.0
            stop_dist = abs(stop - price) / price * 100.0
            if target_dist > 8.0:
                warnings.append(f"止盈距离现价 {target_dist:.2f}%，目标较远，建议分批止盈或改用更近的目标")
            if stop_dist > 5.0:
                warnings.append(f"止损距离现价 {stop_dist:.2f}%，单笔风险偏大，注意仓位")
            if rr is not None and rr > 10.0:
                warnings.append(f"盈亏比 {rr:.2f} > 10，通常意味着目标过远或止损过近，请复核")

        zone_txt = f"{entry_low:,.2f} ~ {entry_high:,.2f}"
        in_zone = bool(entry_low <= price <= entry_high)
        distance_pct = round((price - entry_mid) / entry_mid * 100.0, 3) if entry_mid else None
        max_entry_dist = float(params.get("max_entry_distance_pct") or 5.0)
        if not in_zone:
            warnings.append(f"现价 {price:,.2f} 不在零轴进场区间 {zone_txt}，需等待回归或突破确认")
            if status == "ready" and distance_pct is not None and abs(distance_pct) > max_entry_dist:
                status = "watch"
                warnings.append(
                    f"现价距进场区间 {abs(distance_pct):.2f}% > 最大允许 {max_entry_dist:g}%，等待价格回归"
                )
        warnings.append("零Gamma是期权做市商累计 GEX 过零点，不是硬支撑/硬阻力")
        warnings.append("价格重新站上/跌破零Gamma会改变 Gamma 状态，计划需重新评估")
        warnings.append("Put/Call Wall 为最大持仓行权价，可能被突破，注意事件风险")
        warnings.append(f"计划基于扫描时行情；曲面/资金数据超过 {stale_minutes} 分钟未更新则仅作观察")
        if data_asof:
            warnings.append(
                f"数据时间：曲面 {data_asof.get('surface') or '--'} / "
                f"资金 {data_asof.get('flow') or '--'}"
            )

        return {
            "family": "option_directional",
            "familyLabel": "方向性机会" if strategy == "macro_resonance" else "波动率破位",
            "planType": "gex" if strategy != "neg_gamma" else "breakout",
            "direction": direction,
            "underlying": underlying,
            "entry": {
                "type": "price",
                "ref": self._round_level(price),
                "zone": [self._round_level(entry_low), self._round_level(entry_high)],
                "inZone": in_zone,
                "distancePct": distance_pct,
                "basis": "GEX 零轴 ± 进场缓冲" if strategy != "neg_gamma" else "破位现价 ± 进场缓冲",
            },
            "target": {
                "type": "price",
                "value": self._round_level(target),
                "basis": "Call/Put Wall" if (target_mode != "r_multiple" and target_wall is not None)
                         else f"{target_r:g}R",
            },
            "stop": {
                "type": "price",
                "value": self._round_level(stop),
                "basis": "零轴 ± 止损缓冲",
            },
            "rr": rr,
            "status": status,
            "gex": {
                "zeroGamma": zero, "putWall": put_wall, "callWall": call_wall,
                "gammaZone": "negative" if price < zero else "positive",
            },
            "warnings": warnings,
        }

    def _build_range_plan(self, price: Optional[float], walls: dict, params: dict) -> dict:
        put_wall = _safe_float(walls.get("putWall"))
        call_wall = _safe_float(walls.get("callWall"))
        warnings = [
            "区间收租策略不生成单边止损/止盈；最大亏损取决于卖出期权组合，需预留保证金",
            "收盘突破 Put/Call Wall 区间则区间规则失败，应主动减仓或对冲",
        ]
        return {
            "family": "option_range",
            "familyLabel": "区间收租",
            "planType": "range",
            "direction": "RANGE",
            "entry": {
                "type": "range",
                "ref": self._round_level(price),
                "zone": [self._round_level(put_wall), self._round_level(call_wall)],
                "basis": "Put Wall ~ Call Wall",
            },
            "target": {"type": "range", "value": None, "basis": "赚取 Theta / 波动率回落"},
            "stop": {"type": "range", "value": None, "basis": "突破 Wall 区间则规则失败"},
            "rr": None,
            "status": "range",
            "gex": {"putWall": put_wall, "callWall": call_wall},
            "warnings": warnings,
        }

    def _option_expression(self, main: Optional[dict], direction: str,
                           delta_target: float) -> Optional[dict]:
        """按 Delta 目标选择期权表达；仅作合约代码参考，不估算期权组合盈亏。"""
        if not main:
            return None
        F = _safe_float(main.get("forward"))
        T = _safe_float(main.get("timeYears"))
        if not T:
            td = _safe_float(main.get("tradingDte"))
            T = (td / 244.0) if td else None
        if not (F and T and T > 0):
            return None
        want_call = direction == "LONG"
        best = None
        for s in (main.get("strikes") or []):
            K = _safe_float(s.get("strike"))
            iv = _safe_float(s.get("callIv" if want_call else "putIv")) or _safe_float(s.get("iv"))
            oi = _safe_float(s.get("callOI" if want_call else "putOI")) or 0.0
            if not (K and K > 0 and iv and iv > 0 and oi > 0):
                continue
            d = self._b76_delta(F, K, T, iv, want_call)
            if d is None:
                continue
            target_d = delta_target if want_call else -delta_target
            dist = abs(d - target_d)
            if best is None or dist < best[0]:
                best = (dist, K, iv, d)
        if not best:
            return None
        contract = str(main.get("contract") or "").upper()
        cp = "C" if want_call else "P"
        code = f"{contract}{cp}{best[1]:g}"
        return {
            "code": code,
            "delta": round(best[3], 3),
            "iv": round(best[2], 4),
            "note": "仅作期权合约表达参考，未计期权组合盈亏与保证金",
        }

    def _build_opportunity(self, sym: str, snap: Optional[dict], prev_snap: Optional[dict],
                           hv: Optional[dict], flow: dict, flow_sym: Optional[dict],
                           macro: dict, vix: dict, analysis: dict) -> Optional[dict]:
        meta = self.symbol_meta.get(sym) or {}
        name = meta.get("name") or sym
        exchange = meta.get("exchange") or ""
        mult = _safe_float(meta.get("mult")) or 1.0
        r = _safe_float(meta.get("r")) or 0.018
        sector = (self._sector_of(sym, flow_sym, meta))

        expiries = (snap or {}).get("data", {}).get("expiries") or []
        main = self._pick_main_expiry(expiries)
        if not main:
            return None

        F = _safe_float(main.get("forward"))
        T = _safe_float(main.get("timeYears"))
        if not T:
            td = _safe_float(main.get("tradingDte"))
            T = (td / 244.0) if td else None
        atm_iv = self._atm_iv(main)
        hv20 = _safe_float((hv or {}).get("hv20"))
        # 审计 P0-3：VRP 改用 30D 恒定期限 IV（夹逼30D两个月 SVI 总方差插值），
        # 不再用近月 ATM IV（近月 DTE 每天变，3日IV与20日HV不可比）。缺失时退回近月口径。
        iv30, _iv30_method = self._constant_maturity_iv(snap, expiries, target_dte=30)
        vrp_base = iv30 if iv30 is not None else atm_iv
        vrp = (vrp_base - hv20) if (vrp_base is not None and hv20 is not None) else None
        svi = self._svi_for(snap, main)
        walls = self._gex_levels(main, mult, r, svi=svi)
        rr25 = self._rr25(main)
        prev_rr25 = None
        if prev_snap:
            prev_main = self._pick_main_expiry((prev_snap.get("data") or {}).get("expiries") or [])
            if prev_main:
                prev_rr25 = self._rr25(prev_main)
        rr_chg = (rr25 - prev_rr25) if (rr25 is not None and prev_rr25 is not None) else None

        price = _safe_float((flow_sym or {}).get("price")) or F
        # 审计 P0-1：Gamma 区域/零轴/墙位比较必须用「同一到期月」价格锚（主力月 forward），
        # 不能用全合约加权价（换月/价差可使其偏离主力月 3%+，翻转 Gamma 区域符号）。
        anchor = F if (F and F > 0) else price
        chg_pct = _safe_float((flow_sym or {}).get("chgPct"))
        flow_yi = _safe_float((flow_sym or {}).get("netFlowYi"))
        flow_rank = (flow.get("rank") or {}).get(sym)
        sector_rank = (flow.get("sectorRank") or {}).get(sector)

        vix_map = vix.get("symbols") or {}
        vix_item = vix_map.get(sym) or {}
        vix_val = _safe_float(vix_item.get("vix"))
        vix_delta = _safe_float(vix_item.get("deltaVix"))
        if vix_delta is None:
            vix_delta = _safe_float(vix.get("deltaCvix"))
        cvix_delta = _safe_float(vix.get("deltaCvix")) or 0.0

        term = self._term_metric(sym, analysis)
        wh = self._warehouse_metric(sym)

        macro_sector_ok = sector in (macro.get("favorableSectors") or [])
        macro_ok = bool(macro.get("ok") and macro_sector_ok)

        zero_gamma = walls.get("zeroGamma")
        gamma_zone = "unknown"
        if zero_gamma is not None and anchor is not None:
            gamma_zone = "negative" if anchor < zero_gamma else "positive"

        # ---------- 4 套规则打分 ----------
        rules = {}
        reasons = []

        # 1) 负Gamma踩踏突破
        s = 0.0
        if (vrp is not None and vrp < -0.05 and zero_gamma is not None and anchor is not None
                and anchor < zero_gamma and flow_yi is not None and flow_yi < 0):
            s_vrp = _clamp((-vrp - 0.05) / 0.05)
            s_zone = _clamp((zero_gamma - anchor) / max(anchor, 1e-9) / 0.04)
            s_flow = _clamp(-flow_yi / 3.0)
            s = 100.0 * (0.35 * s_vrp + 0.35 * s_zone + 0.30 * s_flow)
            reasons.append("VRP< -5%")
            reasons.append("现价位于零Gamma左侧")
            reasons.append("资金净流出")
        rules["neg_gamma"] = round(s, 1)

        # 2) 高VRP减震收租
        s = 0.0
        inside_walls = (anchor is not None and walls.get("putWall") is not None and walls.get("callWall") is not None
                        and walls["putWall"] <= anchor <= walls["callWall"])
        vix_falling = ((vix_delta is not None and vix_delta <= -0.1) or cvix_delta <= -0.2)
        if vrp is not None and vrp > 0.05 and inside_walls and vix_falling:
            s_vrp = _clamp((vrp - 0.05) / 0.08)
            s_vix = _clamp((-min(vix_delta or 0.0, 0.0)) / 2.0) if (vix_delta or 0) < 0 else _clamp(-cvix_delta / 2.0)
            s = 100.0 * (0.45 * s_vrp + 0.30 * 0.90 + 0.25 * s_vix)
            reasons.append("VRP> +5%")
            reasons.append("价格位于 Put/Call Wall 区间")
            reasons.append("商品VIX回落")
        rules["vrp_sell"] = round(s, 1)

        # 3) 结构极值月差
        s = 0.0
        if term and term.get("extreme"):
            wr_ok = bool(wh and wh.get("alert"))  # |z| >= 1.5 才视为仓单异动
            signal_ok = bool(term.get("activeSignal"))
            if wr_ok or signal_ok:
                pct = term.get("pct") or 50.0
                edge = ((10.0 - pct) if pct < 10 else (pct - 90.0)) / 10.0
                s_ext = 0.60 + 0.40 * _clamp(edge)
                if wh and wh.get("z") is not None:
                    s_wr = _clamp(abs(wh["z"]) / 2.5)
                elif signal_ok:
                    s_wr = 0.60
                else:
                    s_wr = 0.0
                if signal_ok:
                    s_wr = max(s_wr, 0.60)
                s = 100.0 * (0.60 * s_ext + 0.40 * s_wr)
                if not wr_ok:
                    # 仅期限结构异动、无仓单确认 → 只保留观察，不进入合格池
                    s = min(s, 55.0)
                reasons.append("月差历史极值分位")
                reasons.append("仓单异动" if wr_ok else "结构异动信号（待仓单确认）")
        rules["term_extreme"] = round(s, 1)

        # 4) 宏观资金共振：顺风板块 + 板块/品种资金双靠前 + 25D RR 走强
        s = 0.0
        rr_strong = (rr_chg is not None and rr_chg >= 0.005) or (rr_chg is None and rr25 is not None and rr25 >= 0.02)
        sector_flow_ok = bool(sector_rank is not None and sector_rank <= 3)
        symbol_flow_ok = bool(flow_rank is not None and flow_rank <= 12)
        if macro_ok and sector_flow_ok and symbol_flow_ok and rr_strong and rr25 is not None:
            s_sector = _clamp((4 - sector_rank) / 3.0)
            s_flow = _clamp((13 - flow_rank) / 12.0)
            if rr_chg is not None:
                s_rr = _clamp(rr_chg / 0.02)
            else:
                s_rr = _clamp(rr25 / 0.04)
            s = 100.0 * (0.20 + 0.25 * s_sector + 0.30 * s_flow + 0.25 * s_rr)
            reasons.append(f"{macro.get('quadrant')}顺风板块")
            reasons.append("板块/品种资金靠前")
            reasons.append("25D RR偏度走强")
        rules["macro_resonance"] = round(s, 1)

        strategy = max(rules.items(), key=lambda kv: kv[1])[0]
        best_score = rules.get(strategy) or 0.0
        triggered = best_score > 0
        if not triggered:
            best_score = 0.0
            strategy = "watch"
        strategy = str(strategy)
        bonus = 4.0 * max(0, sum(1 for v in rules.values() if v > 0) - 1)
        score = round(min(100.0, best_score + bonus), 1)
        qualified = bool(score >= 60.0)

        if triggered:
            logic = self._build_logic(
                strategy, sym, name, price, chg_pct, score, vrp, atm_iv, hv20,
                zero_gamma, walls, price, term, wh, macro, sector, sector_rank,
                flow_rank, flow_yi, rr25, rr_chg, vix_val, vix_delta,
            )
        else:
            logic = self._watch_logic(sym, name, vrp, atm_iv, hv20, zero_gamma,
                                      price, flow_yi, term, wh, macro, sector)
        direction = self._direction(strategy, term, gamma_zone, price, walls, rr25)

        # 复盘留档：主力合约（与曲面主力到期月一致）与结构极值近远月腿
        main_contract = str(main.get("contract") or "").lower()
        main_contract_display = main_contract.upper()
        spread_legs = None
        if strategy == "term_extreme" and term and term.get("near") and term.get("far"):
            def _leg_code(ym: Any) -> str:
                s = str(ym).strip()
                return s.lower() if s[:1].isalpha() else f"{sym.lower()}{s}"
            spread_legs = [_leg_code(term.get("near")), _leg_code(term.get("far"))]

        # ---------- 交易计划（命名 / 双腿 / 进场 / 止盈 / 止损） ----------
        params = self.params or {}
        spread_params = params.get("spread") or {}
        single_params = params.get("single_side") or {}
        display_params = params.get("display") or {}
        data_asof = {
            "surface": ((snap or {}).get("data") or {}).get("tradingDay"),
            "surfaceSavedAt": ((snap or {}).get("data") or {}).get("savedAt"),
            "hv": (hv or {}).get("asOf"),
            "hvSource": (hv or {}).get("source"),
            "flow": flow.get("asOf"),
            "vix": vix.get("asOf"),
            "term": analysis.get("date") if analysis else None,
            "warehouse": (wh or {}).get("asOf"),
        }

        family = "watch"
        family_label = "观察"
        dir_enum = ""
        legs: List[dict] = []
        if strategy == "term_extreme" and term:
            dir_enum = "SPREAD_LONG" if (term.get("pct") or 50) < 10 else "SPREAD_SHORT"
            family, family_label = "futures_spread", "期货跨期套利"
            near_side = "long" if dir_enum == "SPREAD_LONG" else "short"
            far_side = "short" if dir_enum == "SPREAD_LONG" else "long"
            legs = [
                {
                    "code": term.get("nearCode") or f"{sym}{term.get('near')}",
                    "kind": "futures", "role": "near", "side": near_side,
                    "refPrice": term.get("pxNear"), "oi": term.get("oiNear"),
                    "dte": term.get("dteNear"), "oiRank": term.get("oiRankNear"),
                },
                {
                    "code": term.get("farCode") or f"{sym}{term.get('far')}",
                    "kind": "futures", "role": "far", "side": far_side,
                    "refPrice": term.get("pxFar"), "oi": term.get("oiFar"),
                    "dte": term.get("dteFar"), "oiRank": term.get("oiRankFar"),
                },
            ]
        elif strategy == "macro_resonance":
            dir_enum = "LONG" if (rr25 is not None and rr25 > 0) else "SHORT"
            family, family_label = "option_directional", "方向性机会"
            legs = [{
                "code": main_contract_display, "kind": "futures", "role": "underlying",
                "side": "long" if dir_enum == "LONG" else "short",
                "refPrice": price,
            }]
        elif strategy == "neg_gamma":
            dir_enum = "SHORT"
            family, family_label = "option_directional", "波动率破位"
            legs = [{
                "code": main_contract_display, "kind": "futures", "role": "underlying",
                "side": "short", "refPrice": price,
            }]
        elif strategy == "vrp_sell":
            dir_enum = "RANGE"
            family, family_label = "option_range", "区间收租"
            legs = [{
                "code": main_contract_display, "kind": "futures", "role": "underlying",
                "side": "range", "refPrice": price,
            }]

        trade_plan = None
        if strategy == "term_extreme" and term:
            trade_plan = self._build_spread_plan(term, dir_enum, spread_params, legs)
        elif strategy == "macro_resonance":
            trade_plan = self._build_gex_plan(
                strategy, dir_enum, price, walls, single_params, main_contract_display, data_asof
            )
        elif strategy == "neg_gamma" and bool(single_params.get("enable_neg_gamma", True)):
            trade_plan = self._build_gex_plan(
                strategy, "SHORT", price, walls, single_params, main_contract_display, data_asof
            )
        elif strategy == "vrp_sell":
            trade_plan = self._build_range_plan(price, walls, single_params)

        if trade_plan and display_params.get("show_option_expression") and strategy in ("macro_resonance", "neg_gamma"):
            expr = self._option_expression(
                main, dir_enum, float(display_params.get("option_delta") or 0.30)
            )
            if expr:
                trade_plan["optionExpression"] = expr

        plan_ok = bool(strategy != "watch")
        if strategy == "term_extreme":
            plan_ok = bool(term and term.get("liquidityOk") and trade_plan and trade_plan.get("status") == "ready")
        elif strategy in ("macro_resonance", "neg_gamma"):
            plan_ok = bool(trade_plan and trade_plan.get("status") == "ready")
        elif strategy == "vrp_sell":
            plan_ok = bool(trade_plan)
        if not plan_ok and strategy in ("term_extreme", "macro_resonance", "neg_gamma"):
            qualified = False
            if trade_plan and trade_plan.get("status") == "watch":
                reasons.append("交易计划盈亏比不足，降级观察")
            elif strategy == "term_extreme" and not (term and term.get("liquidityOk")):
                reasons.append("月差腿流动性不足，降级观察")
            elif trade_plan and trade_plan.get("status") == "insufficient":
                reasons.append("交易计划数据不足，降级观察")

        scan_spread = term.get("spread") if (strategy == "term_extreme" and term) else None
        scan_pct = term.get("pct") if (strategy == "term_extreme" and term) else None
        scan_z = term.get("z") if (strategy == "term_extreme" and term) else None

        return {
            "symbol": sym,
            "name": name,
            "exchange": exchange,
            "sector": sector,
            "price": round(price, 3) if price is not None else None,
            "chgPct": round(chg_pct, 2) if chg_pct is not None else None,
            "score": score,
            "qualified": qualified,
            "strategy": strategy,
            "strategyLabel": STRATEGY_META[strategy]["label"],
            "strategyShort": STRATEGY_META[strategy]["short"],
            "direction": direction,
            "mainContract": main_contract,
            "mainExpiryDate": main.get("expiryDate"),
            "spreadLegs": spread_legs,
            "family": family,
            "familyLabel": family_label,
            "legs": legs,
            "tradePlan": trade_plan,
            "planOk": plan_ok,
            "paramsVersion": params.get("version"),
            "scanSpread": scan_spread,
            "scanPct": scan_pct,
            "scanZ": scan_z,
            "putWall": walls.get("putWall"),
            "callWall": walls.get("callWall"),
            "zeroGamma": zero_gamma,
            "gammaZone": gamma_zone,
            "netGexSign": walls.get("netGexSign"),
            "atmIv": round(atm_iv, 4) if atm_iv is not None else None,
            "hv20": round(hv20, 4) if hv20 is not None else None,
            "vrp": round(vrp, 4) if vrp is not None else None,
            "rr25": rr25,
            "rr25Chg": round(rr_chg, 4) if rr_chg is not None else None,
            "vix": vix_val,
            "vixChg": vix_delta,
            "flowYi": flow_yi,
            "flowRank": flow_rank,
            "sectorFlowRank": sector_rank,
            "totalCapYi": _safe_float((flow_sym or {}).get("totalCapYi")),
            "term": term,
            "warehouse": wh,
            "macro": {
                "quadrant": macro.get("quadrant"),
                "label": macro.get("label"),
                "sectorFavorable": macro_sector_ok,
            },
            "rules": rules,
            "reasons": reasons,
            "logic": logic,
            "dataAsOf": data_asof,
            "quality": self._quality_for(sym, snap, main),
        }

    def _sector_of(self, sym: str, flow_sym: Optional[dict], meta: dict) -> str:
        if flow_sym and flow_sym.get("sector"):
            return flow_sym["sector"]
        return self.sector_map.get(sym, "其他")

    def _build_logic(self, strategy: str, sym: str, name: str, price: Optional[float],
                     chg: Optional[float], score: float, vrp: Optional[float],
                     atm_iv: Optional[float], hv20: Optional[float],
                     zero_gamma: Optional[float], walls: dict, px: Optional[float],
                     term: Optional[dict], wh: Optional[dict], macro: dict,
                     sector: str, sector_rank: Optional[int], flow_rank: Optional[int],
                     flow_yi: Optional[float], rr25: Optional[float], rr_chg: Optional[float],
                     vix_val: Optional[float], vix_delta: Optional[float]) -> str:
        if strategy == "neg_gamma":
            flow_abs = abs(flow_yi or 0.0)
            return (
                f"VRP {_fmt_pct((vrp or 0) * 100)}（ATM IV {_fmt_pct((atm_iv or 0) * 100, 1, False)} / "
                f"HV20 {_fmt_pct((hv20 or 0) * 100, 1, False)}）；现价 {_fmt_px(px)} 已跌破零Gamma "
                f"{_fmt_px(zero_gamma)}，进入做市商负Gamma踩踏区；当日资金净流出 {flow_abs:.2f}亿，"
                f"价格下行易被卖方对冲放大。"
            )
        if strategy == "vrp_sell":
            vix_txt = f"{vix_val:.2f}" if vix_val is not None else "--"
            dv = f"{vix_delta:+.2f}" if vix_delta is not None else "--"
            return (
                f"VRP {_fmt_pct((vrp or 0) * 100)}，IV 显著高于 HV20；现价 {_fmt_px(px)} 位于 Put Wall "
                f"{_fmt_px(walls.get('putWall'))} 与 Call Wall {_fmt_px(walls.get('callWall'))} 之间，"
                f"商品VIX {vix_txt}（Δ{dv}）回落，适合卖出宽跨式收租。"
            )
        if strategy == "term_extreme":
            if not term:
                return "期限结构数据暂缺，暂无法形成月差极值判断。"
            side = "低分位" if (term.get("pct") or 50) < 10 else "高分位"
            spread = term.get("spread")
            spread_txt = f"{spread:+.2f}" if spread is not None else "--"
            near_code = term.get("nearCode") or term.get("near") or "--"
            far_code = term.get("farCode") or term.get("far") or "--"
            wh_txt = ""
            if wh:
                q_txt = f"{wh.get('q'):,.0f}" if wh.get("q") is not None else "--"
                if wh.get("z") is not None:
                    wh_txt = f"；仓单 {q_txt} 手，日增 {(_safe_float(wh.get('chg')) or 0):+.0f} 手（z={wh.get('z')}，{wh.get('trend')}）"
                else:
                    wh_txt = f"；仓单日增 {(_safe_float(wh.get('chg')) or 0):+.0f} 手"
            liq_txt = ""
            if not term.get("liquidityOk"):
                liq_txt = f"；{term.get('liquidityNote') or '腿流动性不足'}"
            return (
                f"{near_code}−{far_code} 月差（近月−远月）{spread_txt}，处于近 {term.get('n')} 日 "
                f"{term.get('pct')}% {side}（z={term.get('z')}，{term.get('tag') or '结构观察'}）{wh_txt}{liq_txt}，"
                f"近端结构或继续驱动月差回归/扩张。"
            )
        if strategy == "macro_resonance":
            rr_txt = _fmt_pct((rr25 or 0) * 100) if rr25 is not None else "--"
            rr_chg_txt = f"（较前值 {rr_chg:+.2f}pct）" if rr_chg is not None else ""
            return (
                f"宏观处于「{macro.get('quadrant')}」象限，{sector}为顺风板块；板块资金净流入排名第 "
                f"{sector_rank or '--'}，品种资金排名第 {flow_rank or '--'}（{_fmt_yi(flow_yi)}）；"
                f"25D RR {rr_txt}{rr_chg_txt}，偏度走强指向方向性机会。"
            )
        return f"{name}（{sym}）当前未触发完整共振条件，保留观察。"

    def _watch_logic(self, sym: str, name: str, vrp: Optional[float],
                     atm_iv: Optional[float], hv20: Optional[float],
                     zero_gamma: Optional[float], price: Optional[float],
                     flow_yi: Optional[float], term: Optional[dict],
                     wh: Optional[dict], macro: dict, sector: str) -> str:
        bits = []
        if vrp is not None:
            bits.append(f"VRP {_fmt_pct(vrp * 100)}")
        if price is not None:
            if zero_gamma is not None:
                zone = "零Gamma上方（正Gamma区）" if price >= zero_gamma else "零Gamma下方（负Gamma区）"
                bits.append(f"现价 {_fmt_px(price)} 位于{zone} {_fmt_px(zero_gamma)}")
            else:
                bits.append(f"现价 {_fmt_px(price)}")
        if flow_yi is not None:
            bits.append(f"资金{'净流出' if flow_yi < 0 else '净流入'} {abs(flow_yi):.2f}亿")
        if term and term.get("pct") is not None:
            bits.append(f"月差分位 {term.get('pct')}%")
        if wh and wh.get("alert"):
            bits.append(f"仓单异动 z={wh.get('z')}")
        if vrp is not None and vrp < -0.05 and zero_gamma is None:
            tail = "VRP 已低于 -5%，但零Gamma未形成有效过零点，负Gamma条件不完整"
        else:
            tail = "四项共振条件尚未同时满足，保留观察"
        body = "；".join(bits)
        return f"{body}；{tail}。" if body else f"{name}（{sym}）{tail}。"

    @staticmethod
    def _leg_side_cn(side: str) -> str:
        return {"long": "多", "short": "空", "range": "区间"}.get(str(side or ""), "--")

    def _legs_text(self, legs: List[dict]) -> str:
        parts = []
        for leg in legs or []:
            code = str(leg.get("code") or "")
            side = str(leg.get("side") or "")
            if not code:
                continue
            if side == "range":
                parts.append(code)
            else:
                parts.append(f"{self._leg_side_cn(side)} {code}")
        return " / ".join(parts)

    def _plan_text(self, plan: Optional[dict]) -> str:
        if not plan:
            return ""
        family = plan.get("family")
        entry = plan.get("entry") or {}
        target = plan.get("target") or {}
        stop = plan.get("stop") or {}
        rr = plan.get("rr")
        rr_txt = f"{rr:.2f}" if isinstance(rr, (int, float)) else "--"
        if family == "futures_spread":
            zone = entry.get("zone") or [None, None]
            return (
                f"开仓价差 {_fmt_px(entry.get('ref'))}"
                f"（区间 {_fmt_px(zone[0])} ~ {_fmt_px(zone[1])}）｜"
                f"止盈 {_fmt_px(target.get('value'))}｜止损 {_fmt_px(stop.get('value'))}｜R:R {rr_txt}"
            )
        if family == "option_directional":
            zone = entry.get("zone") or [None, None]
            return (
                f"进场 {_fmt_px(zone[0])} ~ {_fmt_px(zone[1])}｜"
                f"止损 {_fmt_px(stop.get('value'))}｜止盈 {_fmt_px(target.get('value'))}｜R:R {rr_txt}"
            )
        if family == "option_range":
            zone = entry.get("zone") or [None, None]
            return f"区间 {_fmt_px(zone[0])} ~ {_fmt_px(zone[1])}（突破区间则规则失效）"
        return ""

    def _direction(self, strategy: str, term: Optional[dict], gamma_zone: str,
                   price: Optional[float], walls: dict, rr25: Optional[float]) -> str:
        if strategy == "neg_gamma":
            return "顺势偏空（买入看跌 / 熊市价差）；若波动放大可考虑买入跨式"
        if strategy == "vrp_sell":
            return "卖出宽跨式 / 铁鹰，赚取 Theta 与波动率回落"
        if strategy == "term_extreme":
            near = (term or {}).get("nearCode") or (term or {}).get("near") or "近月"
            far = (term or {}).get("farCode") or (term or {}).get("far") or "远月"
            if term and (term.get("pct") or 50) < 10:
                return f"正套：多 {near} / 空 {far}（期货跨期，价差=近月−远月，博弈月差回归）"
            return f"反套：空 {near} / 多 {far}（期货跨期，价差=近月−远月，博弈月差回归）"
        if strategy == "macro_resonance":
            if rr25 is not None and rr25 > 0:
                return "顺周期偏多（牛市价差 / 卖出看跌价差）"
            return "顺周期偏空（熊市价差 / 买入看跌）"
        return "等待信号确认"

    # ------------------------------------------------------------------
    # 飞书卡片 / 推送
    # ------------------------------------------------------------------
    def _session_of(self, session: Optional[str], now: datetime) -> str:
        s = str(session or "").lower()
        if s in ("pre", "post", "night", "manual"):
            return s
        if now.hour < 12:
            return "pre"
        if now.hour < 20:
            return "post"
        return "night"

    @staticmethod
    def _session_label(session: str) -> str:
        return {
            "pre": "盘前早报",
            "post": "日盘复盘",
            "night": "夜盘前瞻",
            "manual": "手动推送",
        }.get(session, "机会扫描")

    def build_feishu_card(self, scan: dict, items: List[dict], session: str,
                          now: Optional[datetime] = None) -> dict:
        now = now or datetime.now()
        slot = self._session_label(session)
        template = "blue" if session == "pre" else "purple"
        title = f"《商品量化投顾扫描日报 · {now.strftime('%Y-%m-%d %H:%M')}》"

        macro = scan.get("macro") or {}
        vix = scan.get("vix") or {}
        senti = scan.get("sentiment") or {}
        display = (self.params or {}).get("display") or {}
        macro_line = (
            f"**宏观象限**：{macro.get('quadrant') or '数据暂缺'}"
            f"　｜　**商品VIX**：{vix.get('cvix') if vix.get('cvix') is not None else '--'}"
            f"（{vix.get('regime') or '--'}，Δ{vix.get('delta') if vix.get('delta') is not None else 0:+.2f}）"
            f"　｜　**市场情绪**：{senti.get('score') if senti.get('score') is not None else '--'}"
            f"（{senti.get('regime') or '--'}）"
        )
        fresh = scan.get("dataFreshness") or {}
        fresh_line = (
            f"**数据截取**：曲面 {_fmt_stamp(fresh.get('surfaceLatest'))} ｜ 资金 {_fmt_stamp(fresh.get('flow'))}"
            f" ｜ VIX {_fmt_stamp(fresh.get('vix'))} ｜ 仓单/期限 {_fmt_stamp(fresh.get('termStruct'))}"
        )

        elements = [
            {"tag": "div", "text": {"tag": "lark_md", "content": f"**{slot}｜宏观与情绪定调**\n{macro_line}"}},
            {"tag": "div", "text": {"tag": "lark_md", "content": fresh_line}},
            {"tag": "hr"},
        ]

        if not items:
            elements.append({
                "tag": "div",
                "text": {"tag": "lark_md", "content": "**今日共振机会**\n当前未扫描到满足完整条件的共振机会，建议保持观望，等待 IV / 资金 / 结构信号进一步确认。"},
            })
        else:
            qualified_count = sum(1 for x in items if x.get("qualified"))
            header_txt = f"**今日 Top {len(items)} 共振机会**"
            if qualified_count < len(items):
                header_txt += f"（其中 {qualified_count} 个满足完整共振条件，其余为观察）"
            elements.append({"tag": "div", "text": {"tag": "lark_md", "content": header_txt}})
            for i, o in enumerate(items, 1):
                mark = "" if o.get("qualified") else " · 观察"
                score = o.get("score")
                family = o.get("familyLabel") or ""
                fam_txt = f" · {family}" if family else ""
                legs_txt = self._legs_text(o.get("legs") or [])
                plan = o.get("tradePlan") or {}
                plan_txt = self._plan_text(plan)
                plan_status = str(plan.get("status") or "")
                status_txt = {
                    "ready": "计划成立", "watch": "盈亏比不足·观察",
                    "insufficient": "数据不足·观察", "illiquid": "流动性不足·观察",
                    "invalid": "计划方向不成立", "range": "区间规则",
                }.get(plan_status, "")
                lines = [
                    f"**{i}. {o.get('name')} {o.get('symbol')}{fam_txt} · {o.get('strategyLabel')}{mark}**　`{score:.1f} 分`",
                    f"**合约**：{legs_txt or o.get('mainContract') or '--'}",
                    f"**现价**：{_fmt_px(o.get('price'))}（{_fmt_pct(o.get('chgPct'))}）　"
                    f"**Put Wall**：{_fmt_px(o.get('putWall'))}　**Call Wall**：{_fmt_px(o.get('callWall'))}　"
                    f"**零Gamma**：{_fmt_px(o.get('zeroGamma'))}",
                    f"**核心逻辑**：{o.get('logic')}",
                ]
                if plan_txt and display.get("show_plan_in_card", True):
                    lines.append(f"**交易计划**（{status_txt or '参考'}）：{plan_txt}")
                    expr = plan.get("optionExpression") or {}
                    if expr.get("code"):
                        lines.append(f"**期权表达**：`{expr.get('code')}`（Δ {expr.get('delta')}，仅代码参考）")
                    warns = plan.get("warnings") or []
                    if warns and display.get("show_risk_warnings", True):
                        lines.append(f"**风险提示**：{'；'.join(str(w) for w in warns[:3])}")
                lines.append(f"**方向参考**：{o.get('direction')}")
                elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}})
                if i < len(items):
                    elements.append({"tag": "hr"})

        elements.append({
            "tag": "note",
            "elements": [{
                "tag": "plain_text",
                "content": "合规提示：本内容由本地量化工作台自动生成，仅用于内部研究参考，不构成任何投资建议。"
                           "期权交易具有杠杆与波动风险，请根据自身风险承受能力独立决策。",
            }],
        })

        return {
            "msg_type": "interactive",
            "card": {
                "config": {"wide_screen_mode": True},
                "header": {
                    "template": template,
                    "title": {"tag": "plain_text", "content": title},
                },
                "elements": elements,
            },
        }

    def _feishu_post(self, webhook: str, secret: str, payload: dict, timeout: float = 12.0) -> dict:
        body = dict(payload)
        if secret:
            ts, sign = _sign_feishu(secret)
            body["timestamp"] = ts
            body["sign"] = sign
        try:
            r = requests.post(webhook, json=body, timeout=timeout)
        except Exception as e:
            return {"ok": False, "httpStatus": None, "code": None, "message": f"网络异常: {str(e)[:160]}"}
        text = (r.text or "")[:500]
        code = None
        msg = ""
        try:
            data = r.json()
            code = data.get("code", data.get("StatusCode"))
            msg = data.get("msg") or data.get("StatusMessage") or ""
        except Exception:
            msg = text
        ok = bool(r.status_code == 200 and (code in (0, None)))
        return {
            "ok": ok,
            "httpStatus": r.status_code,
            "code": code,
            "message": msg or text,
            "raw": text,
        }

    def _get_tenant_token(self, app_id: str, app_secret: str) -> Optional[str]:
        try:
            r = requests.post(
                f"{FEISHU_API_BASE}/auth/v3/tenant_access_token/internal",
                json={"app_id": app_id, "app_secret": app_secret},
                timeout=10,
            )
            data = r.json()
            if data.get("code") == 0:
                return data.get("tenant_access_token")
            print(f"[投顾/飞书] 获取 tenant_access_token 失败: {data.get('msg')}")
        except Exception as e:
            print(f"[投顾/飞书] 获取 tenant_access_token 异常: {e}")
        return None

    def _upload_image(self, token: str, image_bytes: bytes) -> Optional[str]:
        try:
            r = requests.post(
                f"{FEISHU_API_BASE}/im/v1/images",
                headers={"Authorization": f"Bearer {token}"},
                data={"image_type": "message"},
                files={"image": ("advisor_report.png", image_bytes, "image/png")},
                timeout=20,
            )
            data = r.json()
            if data.get("code") == 0:
                return (data.get("data") or {}).get("image_key")
            print(f"[投顾/飞书] 图片上传失败: {data.get('msg')}")
        except Exception as e:
            print(f"[投顾/飞书] 图片上传异常: {e}")
        return None

    def push_to_feishu(self, payload: dict) -> dict:
        with self._push_lock:
            with self._cfg_lock:
                cfg = dict(self.config)
            webhook = str((payload or {}).get("webhook") or cfg.get("webhook") or "").strip()
            payload_secret = (payload or {}).get("secret")
            secret = str(payload_secret if payload_secret else (cfg.get("secret") or "")).strip()
            if not webhook:
                return {"ok": False, "error": "未配置飞书 Webhook URL，请先在 ⚙ 飞书定时配置 中填写。"}
            if not self._is_feishu_url(webhook):
                return {"ok": False, "error": "Webhook URL 需为 https://open.feishu.cn/... 或 open.larksuite.com 域名"}

            now = datetime.now()
            session = self._session_of((payload or {}).get("session"), now)
            force = bool((payload or {}).get("force", False))
            scan = self.scan_market_opportunities(force=force)

            req_symbols = (payload or {}).get("symbols") or []
            req_set = {str(s).upper() for s in req_symbols if s}
            items_all = scan.get("opportunities") or []

            def _is_low_conf(o: dict) -> bool:
                return bool((o.get("quality") or {}).get("lowConfidence"))

            blocked = [o for o in items_all if _is_low_conf(o)]
            if req_set:
                requested = [o for o in items_all if o.get("symbol") in req_set]
                items = [o for o in requested if not _is_low_conf(o)]
                if not items:
                    return {
                        "ok": False,
                        "error": "selected_symbols_low_confidence",
                        "tip": "所选品种数据完备度不足（IV样本<20日 / RMSE超限 / EOD未同步），已阻止高优交易提醒",
                        "blockedLowConfidence": len(requested),
                        "blockedSymbols": [o.get("symbol") for o in requested],
                    }
            else:
                qualified = [o for o in items_all if o.get("qualified") and not _is_low_conf(o)]
                if not qualified:
                    return {
                        "ok": False,
                        "error": "no_high_confidence_opportunity",
                        "tip": "当前无高置信合格机会；低置信/数据积攒中品种不会触发高优飞书交易提醒",
                        "blockedLowConfidence": len(blocked),
                        "blockedSymbols": [o.get("symbol") for o in blocked[:8]],
                    }
                items = qualified
            top_n = int(cfg.get("top_n") or 5)
            limit = max(3, min(10, top_n))
            if req_set:
                limit = min(8, max(limit, len(req_set)))
            items = items[:limit]

            card = self.build_feishu_card(scan, items, session, now)
            fmt = str((payload or {}).get("format") or cfg.get("push_format") or "image").strip().lower()
            if fmt not in ("image", "text"):
                fmt = "image"

            res = {"ok": False, "message": ""}
            image_result = {"attempted": False, "ok": False, "note": "", "mode": fmt}
            format_used = "text"

            if fmt == "image":
                img_bytes = None
                img_note = ""
                image_data = (payload or {}).get("image")
                if image_data:
                    try:
                        raw = str(image_data)
                        if raw.startswith("data:"):
                            raw = raw.split(",", 1)[1] if "," in raw else raw
                        img_bytes = base64.b64decode(raw)
                        img_note = "前端客户版长图"
                    except Exception as e:
                        img_note = f"前端长图解析失败：{str(e)[:120]}"
                if img_bytes is None:
                    try:
                        from digest_screenshot import capture_advisor_report
                        img_bytes, img_note = capture_advisor_report(
                            [o.get("symbol") for o in items]
                        )
                    except Exception as e:
                        img_note = f"长图生成失败：{str(e)[:160]}"
                if img_bytes is not None and len(img_bytes) > 10 * 1024 * 1024:
                    img_note = f"长图超过 10MB（{len(img_bytes) // 1024}KB）"
                    img_bytes = None

                if img_bytes is not None:
                    if cfg.get("app_id") and cfg.get("app_secret"):
                        image_result["attempted"] = True
                        try:
                            token = self._get_tenant_token(cfg["app_id"], cfg["app_secret"])
                            if not token:
                                raise ValueError("tenant_access_token 获取失败")
                            image_key = self._upload_image(token, img_bytes)
                            if not image_key:
                                raise ValueError("im/v1/images 上传失败")
                            img_res = self._feishu_post(
                                webhook, secret,
                                {"msg_type": "image", "content": {"image_key": image_key}},
                            )
                            image_result.update({"ok": bool(img_res.get("ok")), "note": img_note})
                            if img_res.get("ok"):
                                res = img_res
                                format_used = "image"
                            else:
                                image_result["note"] = (
                                    img_note + " · 图片消息发送失败："
                                    + str(img_res.get("message") or "")
                                )[:200]
                        except Exception as e:
                            image_result["note"] = (img_note + " · " + str(e))[:200]
                    else:
                        image_result["note"] = "未配置 app_id/app_secret，无法上传长图"
                else:
                    image_result["note"] = img_note or "长图生成失败"

            # 文本卡片：文本模式，或图片模式失败时回退
            if format_used != "image":
                res = self._feishu_post(webhook, secret, card)

            out = {
                "ok": bool(res.get("ok")),
                "ts": now.strftime("%Y-%m-%d %H:%M:%S"),
                "session": session,
                "sessionLabel": self._session_label(session),
                "format": format_used,
                "requestedFormat": fmt,
                "pushedCount": len(items),
                "qualifiedCount": sum(1 for o in items if o.get("qualified")),
                "blockedLowConfidence": len(blocked),
                "qualityGate": {
                    "rmseLimitBp": QUALITY_RMSE_LIMIT_BP,
                    "ivRankMinDays": QUALITY_IV_RANK_MIN_DAYS,
                    "lowConfidenceTotal": len(blocked),
                },
                "symbols": [o.get("symbol") for o in items],
                "httpStatus": res.get("httpStatus"),
                "code": res.get("code"),
                "message": res.get("message"),
                "raw": res.get("raw"),
                "image": image_result,
                "scanGeneratedAt": scan.get("generatedAt"),
                "cached": scan.get("cached", False),
            }
            self._last_push = out
            label = "长图" if format_used == "image" else "文本卡片"
            if out["ok"]:
                log_msg = f"推送成功 · {len(items)} 个机会 · {label}"
            else:
                log_msg = f"推送失败 · {out.get('message') or 'unknown'}"
            self._log_run(
                session,
                out["ok"],
                log_msg,
                len(items),
                ts=out["ts"],
            )
            return out

    # ------------------------------------------------------------------
    # API 路由
    # ------------------------------------------------------------------
    def _register_routes(self):
        app = self.app

        @app.get("/api/advisor/scan")
        def api_advisor_scan(force: bool = Query(False, description="跳过 90 秒扫描缓存")):
            try:
                return self.scan_market_opportunities(force=force)
            except Exception as e:
                return JSONResponse(status_code=500, content={
                    "ok": False, "error": f"advisor_scan_failed: {e}",
                    "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })

        # ---------- 盘后复盘：留档 / 验证 / 推送 ----------
        @app.get("/api/advisor/review")
        def api_advisor_review(date: str = Query("", description="交易日 YYYYMMDD / YYYY-MM-DD，留空取最新")):
            try:
                return self.review_engine.build_payload(date)
            except Exception as e:
                return JSONResponse(status_code=500, content={
                    "ok": False, "error": f"advisor_review_failed: {e}",
                    "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })

        @app.get("/api/advisor/review/status")
        def api_advisor_review_status():
            try:
                return {"ok": True, **self.review_engine.status()}
            except Exception as e:
                return JSONResponse(status_code=500, content={"ok": False, "error": str(e)})

        @app.post("/api/advisor/review/run")
        def api_advisor_review_run(payload: dict = Body(default={})):
            try:
                body = payload or {}
                td = body.get("date") or body.get("trade_date") or ""
                return self.review_engine.run_review(td, push=bool(body.get("push", False)))
            except Exception as e:
                return JSONResponse(status_code=500, content={
                    "ok": False, "error": f"advisor_review_run_failed: {e}",
                    "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })

        @app.post("/api/advisor/review/push")
        def api_advisor_review_push(payload: dict = Body(default={})):
            try:
                body = payload or {}
                td = body.get("date") or body.get("trade_date") or ""
                return self.review_engine.push_review(td)
            except Exception as e:
                return JSONResponse(status_code=500, content={
                    "ok": False, "error": f"advisor_review_push_failed: {e}",
                    "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })

        @app.post("/api/advisor/archive/snapshot")
        def api_advisor_archive_snapshot(payload: dict = Body(default={})):
            """手动把当前扫描结果留档（用于补跑 08:45/20:45 或本地验证）"""
            try:
                body = payload or {}
                return self.review_engine.archive_current_scan(
                    batch=body.get("batch") or None,
                    trade_date=body.get("trade_date") or body.get("date") or None,
                )
            except Exception as e:
                return JSONResponse(status_code=500, content={
                    "ok": False, "error": f"advisor_archive_failed: {e}",
                    "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })

        @app.get("/api/advisor/params")
        def api_advisor_params_get():
            return self._public_params()

        @app.post("/api/advisor/params")
        def api_advisor_params_post(payload: dict = Body(default={})):
            try:
                return self.update_params(payload or {})
            except Exception as e:
                return JSONResponse(status_code=500, content={
                    "ok": False, "error": f"advisor_params_save_failed: {e}",
                })

        @app.get("/api/feishu/config")
        def api_feishu_config_get():
            return self._public_config()

        @app.post("/api/feishu/config")
        def api_feishu_config_post(payload: dict = Body(default={})):
            try:
                return self.update_config(payload or {})
            except Exception as e:
                return JSONResponse(status_code=500, content={"ok": False, "error": f"config_save_failed: {e}"})

        @app.get("/api/feishu/status")
        def api_feishu_status():
            return {"ok": True, **self._scheduler_status()}

        @app.post("/api/feishu/push")
        def api_feishu_push(payload: dict = Body(default={})):
            try:
                return self.push_to_feishu(payload or {})
            except Exception as e:
                return JSONResponse(status_code=500, content={
                    "ok": False, "error": f"feishu_push_failed: {e}",
                    "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })

        @app.post("/api/feishu/test")
        def api_feishu_test(payload: dict = Body(default={})):
            """发送一条最小测试卡片，验证 Webhook/签名是否可用"""
            try:
                with self._cfg_lock:
                    cfg = dict(self.config)
                webhook = str((payload or {}).get("webhook") or cfg.get("webhook") or "").strip()
                secret = str((payload or {}).get("secret") or cfg.get("secret") or "").strip()
                if not webhook:
                    return {"ok": False, "error": "未配置 Webhook URL"}
                test_card = {
                    "msg_type": "interactive",
                    "card": {
                        "config": {"wide_screen_mode": True},
                        "header": {
                            "template": "blue",
                            "title": {"tag": "plain_text", "content": "商品量化工作台 · 飞书推送连接测试"},
                        },
                        "elements": [{
                            "tag": "div",
                            "text": {"tag": "lark_md", "content": f"✅ Webhook 连接成功\n服务器时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"},
                        }],
                    },
                }
                res = self._feishu_post(webhook, secret, test_card)
                self._log_run(
                    "test",
                    bool(res.get("ok")),
                    "连接测试成功" if res.get("ok") else f"连接测试失败 · {res.get('message')}",
                    0,
                )
                return res
            except Exception as e:
                return JSONResponse(status_code=500, content={"ok": False, "error": str(e)})

        # 每日收盘数据长图推送（独立配置 + 日志 + 长图预览）
        self.daily_digest.register_routes(app)

    # ------------------------------------------------------------------
    # 定时器
    # ------------------------------------------------------------------
    def _scheduler_loop(self):
        time.sleep(5)
        while not self._stop_event.is_set():
            try:
                now = datetime.now()
                today = now.date()
                hhmm = now.strftime("%H:%M")
                with self._cfg_lock:
                    cfg = dict(self.config)
                trading_day = self._safe_is_trading_day(today)

                # ---------- 08:45 / 20:45 扫描留档（不受 enabled 开关影响） ----------
                if trading_day and hhmm in ARCHIVE_SLOTS:
                    batch = ARCHIVE_SLOTS[hhmm]
                    key = f"{today.isoformat()} archive {hhmm}"
                    if not self._is_fired(key):
                        self._mark_fired(key)
                        trade_d = (self._next_td_local(today) if batch == "2045_night" else today).strftime("%Y%m%d")
                        session = "pre" if hhmm == "08:45" else "night"
                        print(f"[投顾/留档] 定时触发 {hhmm}，扫描并留档 trade_date={trade_d} batch={batch}")
                        archived_ok = False
                        try:
                            scan = self.scan_market_opportunities(force=True)
                            arch = self.review_engine.archive_scan(scan, batch, trade_d)
                            archived_ok = True
                            self._log_run(
                                "archive", True,
                                f"{hhmm} 扫描留档完成 · {trade_d} · {batch} · "
                                f"新增 {arch.get('archived', 0)} 笔 / 已存在 {arch.get('existing', 0)} 笔",
                                arch.get("archived", 0),
                            )
                            print(f"[投顾/留档] {hhmm} 完成: 新增 {arch.get('archived', 0)} 笔 / "
                                  f"已存在 {arch.get('existing', 0)} 笔")
                        except Exception as e:
                            self._unmark_fired(key)
                            self._log_run("archive", False, f"{hhmm} 扫描留档失败：{e}", 0)
                            print(f"[投顾/留档] {hhmm} 失败: {e}")
                        # 扫描卡片推送失败不回滚留档，避免重复扫描
                        if (archived_ok and cfg.get("enabled") and cfg.get("webhook")
                                and hhmm in (cfg.get("times") or [])
                                and self._is_push_day(today, cfg)):
                            try:
                                res = self.push_to_feishu({"session": session, "force": False})
                                print(f"[投顾/飞书] 定时推送 {hhmm}: {'成功' if res.get('ok') else '失败'} · "
                                      f"{res.get('pushedCount', 0)} 个机会 · {res.get('message') or res.get('error') or ''}")
                            except Exception as e:
                                print(f"[投顾/飞书] 定时推送异常 {hhmm}: {e}")

                # ---------- 15:10 收盘验证 + 飞书复盘 ----------
                if trading_day and hhmm == REVIEW_SLOT:
                    key = f"{today.isoformat()} review {hhmm}"
                    if not self._is_fired(key):
                        self._mark_fired(key)
                        push_enabled = bool(cfg.get("enabled") and cfg.get("webhook"))
                        print(f"[投顾/复盘] 定时触发 15:10，开始收盘验证"
                              f"{'并推送飞书' if push_enabled else '（推送未启用）'}...")
                        try:
                            res = self.review_engine.run_review(
                                today.strftime("%Y%m%d"), push=push_enabled, force=True
                            )
                            summary = (res.get("payload") or {}).get("summary") or {}
                            push_res = res.get("push") or {}
                            msg = (f"15:10 复盘完成 · 验证 {res.get('reviewed', 0)} 笔 · "
                                   f"胜率 {_fmt_pct(summary.get('winRate'), 2, False)}")
                            ok = True
                            if push_enabled and push_res and not push_res.get("ok"):
                                ok = False
                                msg += f" · 飞书推送失败：{push_res.get('error') or push_res.get('message') or 'unknown'}"
                            elif push_enabled and push_res and push_res.get("ok"):
                                msg += " · 飞书已推送"
                            self._log_run("review", ok, msg, res.get("reviewed", 0))
                            print(f"[投顾/复盘] {msg}")
                        except Exception as e:
                            self._unmark_fired(key)
                            self._log_run("review", False, f"15:10 复盘失败：{e}", 0)
                            print(f"[投顾/复盘] 15:10 失败: {e}")

                # ---------- 每日收盘数据长图推送（独立时间点，只发图片） ----------
                dp = cfg.get("daily_push") or {}
                if (trading_day and dp.get("enabled") and dp.get("time")
                        and hhmm == dp.get("time")
                        and self._is_push_day(today, {"weekdays_only": dp.get("weekdays_only", True)})):
                    key = f"{today.isoformat()} daily_digest {hhmm}"
                    if not self._is_fired(key):
                        self._mark_fired(key)
                        print(f"[每日收盘] 定时触发 {hhmm}，开始生成数据长图并推送...")
                        try:
                            res = self.daily_digest.run(trigger="scheduled", push=True)
                            print(f"[每日收盘] 定时推送 {hhmm}: "
                                  f"{'成功' if res.get('ok') else '失败'} · {res.get('message') or ''}")
                        except Exception as e:
                            print(f"[每日收盘] 定时推送异常 {hhmm}: {e}")

                # ---------- 其他配置时间点的常规扫描推送 ----------
                if cfg.get("enabled") and cfg.get("webhook"):
                    if (hhmm in (cfg.get("times") or [])
                            and hhmm not in ARCHIVE_SLOTS and hhmm != REVIEW_SLOT):
                        if self._is_push_day(today, cfg):
                            key = f"{today.isoformat()} push {hhmm}"
                            if not self._is_fired(key):
                                self._mark_fired(key)
                                print(f"[投顾/飞书] 定时触发 {hhmm}，开始扫描并推送...")
                                session = "pre" if hhmm < "12:00" else ("post" if hhmm < "20:00" else "night")
                                try:
                                    res = self.push_to_feishu({"session": session, "force": True})
                                    print(f"[投顾/飞书] 定时推送 {hhmm}: {'成功' if res.get('ok') else '失败'} · "
                                          f"{res.get('pushedCount', 0)} 个机会 · "
                                          f"{res.get('message') or res.get('error') or ''}")
                                except Exception as e:
                                    self._unmark_fired(key)
                                    print(f"[投顾/飞书] 定时推送异常 {hhmm}: {e}")

                self._cleanup_fired()
            except Exception as e:
                print(f"[投顾/飞书] 调度循环异常: {e}")
            self._stop_event.wait(timeout=15.0)

    def stop(self):
        self._stop_event.set()


def init_advisor(app: FastAPI, deps: dict) -> AdvisorEngine:
    """由 options_bridge 调用：注册路由 + 启动定时线程"""
    global _ENGINE_REF
    engine = AdvisorEngine(app, deps)
    _ENGINE_REF = engine
    print(f"[投顾] 机会扫描 + 飞书推送已就绪: GET /api/advisor/scan | GET /api/advisor/review | "
          f"POST /api/advisor/review/run | POST /api/advisor/review/push")
    cfg = engine.config
    if cfg.get("enabled"):
        print(f"[投顾] 飞书定时推送已启用: {', '.join(cfg.get('times') or [])} · "
              f"{'仅工作日' if cfg.get('weekdays_only') else '自然日'} · 下次 {engine._next_run(cfg)}")
    else:
        print("[投顾] 飞书定时推送未启用（可在前端 ⚙ 飞书定时配置 中开启）")
    try:
        rev = engine.review_engine.status()
        print(f"[投顾/复盘] 留档时点 08:45 / 20:45 · 收盘验证 {REVIEW_SLOT} · 下次 {rev.get('nextRun') or '--'} · "
              f"DB {rev.get('dbPath')}")
    except Exception as e:
        print(f"[投顾/复盘] 初始化检查失败: {e}")
    return engine


_ENGINE_REF: Optional[AdvisorEngine] = None


def scan_market_opportunities(force: bool = False, symbols: Optional[List[str]] = None) -> dict:
    """模块级扫描入口（供脚本 / 定时任务 / API 统一调用）"""
    if _ENGINE_REF is None:
        return {
            "ok": False,
            "error": "advisor_not_initialized",
            "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "opportunities": [],
        }
    return _ENGINE_REF.scan_market_opportunities(force=force, symbols=symbols)
