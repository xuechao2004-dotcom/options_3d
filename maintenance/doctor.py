# -*- coding: utf-8 -*-
"""
商品量化工作台 · 一键巡检脚本
================================

运行：
    python maintenance/doctor.py

检查项：
    1. 数据新鲜度：曲面快照 / 仓单 / 期限结构 / 资金 / VIX / 情绪
    2. 数据完整性：JSON / JSONL / JS 载荷损坏、品种数量缩水
    3. 接口冒烟：8765 / 8766 / 8767 核心 API
    4. 归档状态：今日归档是否存在、90 天清理是否正常

退出码：
    0 = 无致命错误（允许告警）
    1 = 存在 ❌ 致命错误
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    from safe_io import atomic_save_json, make_validator
except Exception:
    atomic_save_json = None
    make_validator = None

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

try:
    from core_common import exchange_store as store
    from core_common import ops_alert
    from core_common import trading_calendar as cal
except Exception:  # pragma: no cover
    store = None  # type: ignore
    ops_alert = None  # type: ignore
    cal = None  # type: ignore

SURFACE_DIR = BASE_DIR / "surface_snapshots"
VIX_DIR = BASE_DIR / "vix_snapshots"
SENTIMENT_DIR = BASE_DIR / "sentiment_snapshots"
MACRO_CACHE_DIR = BASE_DIR / "macro_cache"
TS_DIR = BASE_DIR / "data" / "ts"
WR_DIR = TS_DIR / "wr"
ARCHIVE_DIR = BASE_DIR / "data" / "archive"
LOG_DIR = BASE_DIR / "logs"

OPT_BASE = "http://127.0.0.1:8765"
FLOW_BASE = "http://127.0.0.1:8766"
MACRO_BASE = "http://127.0.0.1:8767"

EOD_TIME = dtime(16, 30)
EXPECTED_RECEIPT_EXCHANGES = ("DCE", "CZCE", "SHFE", "GFEX")

# 本地请求绕过系统代理，避免 Windows 注册表代理导致 127.0.0.1 访问失败
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

ICONS = {"OK": "✅", "WARN": "⚠️", "FAIL": "❌", "INFO": "ℹ️"}


# ---------------------------------------------------------------------------
# 数据结构与输出
# ---------------------------------------------------------------------------

@dataclass
class Check:
    level: str
    title: str
    detail: str = ""


@dataclass
class Report:
    checks: List[Check] = field(default_factory=list)

    def add(self, level: str, title: str, detail: str = "") -> None:
        self.checks.append(Check(level=level, title=title, detail=detail))

    def extend(self, items: Iterable[Check]) -> None:
        self.checks.extend(items)

    def count(self, level: str) -> int:
        return sum(1 for c in self.checks if c.level == level)


def section(title: str, index: int, total: int, sink: Optional[List[str]] = None) -> None:
    for line in ("", "─" * 78, f"[{index}/{total}] {title}", "─" * 78):
        print(line)
        if sink is not None:
            sink.append(line)


def print_check(check: Check, sink: Optional[List[str]] = None) -> None:
    icon = ICONS.get(check.level, "•")
    lines = [f"  {icon} {check.title}"]
    if check.detail:
        lines.extend(f"     {line}" for line in str(check.detail).splitlines())
    for line in lines:
        print(line)
        if sink is not None:
            sink.append(line)


# ---------------------------------------------------------------------------
# HTTP 工具
# ---------------------------------------------------------------------------

def probe_json(url: str, timeout: float = 30.0) -> Dict[str, Any]:
    """GET 一个 JSON 接口，返回统一结构，不抛出异常。"""
    started = time.time()
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "QuantDoctor/1.0",
                "Accept": "application/json",
                "Cache-Control": "no-cache",
            },
        )
        with _OPENER.open(req, timeout=timeout) as resp:
            status = resp.status
            raw = resp.read()
        elapsed_ms = int((time.time() - started) * 1000)
        if status != 200:
            return {
                "ok": False,
                "status": status,
                "elapsedMs": elapsed_ms,
                "error": f"HTTP {status}",
            }
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception as exc:
            return {
                "ok": False,
                "status": status,
                "elapsedMs": elapsed_ms,
                "error": f"JSON parse failed: {exc}",
            }
        return {"ok": True, "status": status, "elapsedMs": elapsed_ms, "data": data}
    except urllib.error.HTTPError as exc:
        elapsed_ms = int((time.time() - started) * 1000)
        return {
            "ok": False,
            "status": exc.code,
            "elapsedMs": elapsed_ms,
            "error": f"HTTP {exc.code} {exc.reason}",
        }
    except Exception as exc:
        elapsed_ms = int((time.time() - started) * 1000)
        return {"ok": False, "status": None, "elapsedMs": elapsed_ms, "error": str(exc)}


# ---------------------------------------------------------------------------
# 日期与文件工具
# ---------------------------------------------------------------------------

def parse_ymd(text: Any) -> Optional[date]:
    if not text:
        return None
    s = str(text).strip()
    for fmt in ("%Y%m%d", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def prev_weekday(day: date) -> date:
    cur = day
    while cur.weekday() >= 5:
        cur -= timedelta(days=1)
    return cur


def load_js_payload(path: Path) -> Any:
    """解析 window.__TS_XXX__={...} 形式的 JS 数据载荷。"""
    text = path.read_text(encoding="utf-8", errors="replace")
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object found in JS payload")
    return json.loads(text[start:end + 1])


def load_json(path: Path) -> Any:
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return json.load(f)


def scan_jsonl(path: Path) -> Tuple[int, int, str]:
    """返回 (有效行数, 坏行数, 首个坏行描述)。"""
    good = 0
    bad = 0
    first_bad = ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for lineno, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    json.loads(line)
                    good += 1
                except Exception as exc:
                    bad += 1
                    if not first_bad:
                        first_bad = f"line {lineno}: {exc}"
    except Exception as exc:
        return good, bad + 1, f"read failed: {exc}"
    return good, bad, first_bad


def file_date_from_name(path: Path) -> Optional[date]:
    m = re.search(r"(\d{4}-\d{2}-\d{2}|\d{8})", path.name)
    return parse_ymd(m.group(1)) if m else None


# ---------------------------------------------------------------------------
# 上下文：交易日与交易所映射
# ---------------------------------------------------------------------------

def build_context() -> Dict[str, Any]:
    now = datetime.now()
    health = probe_json(f"{OPT_BASE}/health", timeout=8)
    data = health.get("data") if health.get("ok") else None

    ctx: Dict[str, Any] = {
        "now": now,
        "healthOk": bool(data),
        "health": data or {},
        "degraded": False,
        "tradingDay": None,
        "prevTradingDay": None,
        "expectedDay": None,
        "symbolExchange": {},
        "symbolCount": None,
        "eodDone": False,
    }

    if isinstance(data, dict):
        ctx["tradingDay"] = parse_ymd(data.get("tradingDay"))
        ctx["prevTradingDay"] = parse_ymd(data.get("prevTradingDay"))
        ctx["symbolCount"] = data.get("symbolCount")
        if ctx["tradingDay"] and ctx["prevTradingDay"]:
            if ctx["tradingDay"] == now.date() and now.time() >= EOD_TIME:
                ctx["expectedDay"] = ctx["tradingDay"]
            else:
                ctx["expectedDay"] = ctx["prevTradingDay"]

    if not ctx["expectedDay"]:
        ctx["degraded"] = True
        today = now.date()
        if today.weekday() < 5 and now.time() >= EOD_TIME:
            ctx["expectedDay"] = today
        else:
            ctx["expectedDay"] = prev_weekday(today)

    ctx["eodDone"] = (SURFACE_DIR / f".eod_{ctx['expectedDay'].strftime('%Y%m%d')}.done").exists()

    # 交易所映射：优先 /api/symbols，离线时回退 wr.js
    symbols_probe = probe_json(f"{OPT_BASE}/api/symbols", timeout=15)
    if symbols_probe.get("ok") and isinstance(symbols_probe.get("data"), dict):
        for item in symbols_probe["data"].get("symbols") or []:
            sym = str(item.get("symbol") or "").upper()
            ex = str(item.get("exchange") or "").upper()
            if sym and ex:
                ctx["symbolExchange"][sym] = ex
    if not ctx["symbolExchange"]:
        known_exchanges = {"DCE", "CZCE", "SHFE", "GFEX", "INE"}
        try:
            wr = load_js_payload(TS_DIR / "wr.js")
            for sym, item in (wr.get("p") or {}).items():
                ex = str(item.get("ex") or "").upper()
                if sym and ex in known_exchanges:
                    ctx["symbolExchange"][str(sym).upper()] = ex
        except Exception:
            pass
    if not ctx["symbolExchange"]:
        known_exchanges = {"DCE", "CZCE", "SHFE", "GFEX", "INE"}
        try:
            snap = load_js_payload(TS_DIR / "snapshots.js")
            for sym, item in (snap.get("products") or {}).items():
                ex = str(item.get("exchange") or "").upper()
                if sym and ex in known_exchanges:
                    ctx["symbolExchange"][str(sym).upper()] = ex
        except Exception:
            pass

    return ctx


# ---------------------------------------------------------------------------
# 1. 数据新鲜度
# ---------------------------------------------------------------------------

def _date_lag_check(
    name: str,
    latest: Optional[date],
    ctx: Dict[str, Any],
    *,
    expect: Optional[date] = None,
    unknown_level: str = "FAIL",
) -> Check:
    expected = expect or ctx["expectedDay"]
    if latest is None:
        return Check(unknown_level, f"{name}：无可用数据", f"期望最新日期 {expected.isoformat()}")
    if latest >= expected:
        return Check("OK", f"{name}：{latest.isoformat()}", f"应到日期 {expected.isoformat()}，已达标")
    prev_td = ctx.get("prevTradingDay")
    if prev_td and latest >= prev_td:
        return Check("WARN", f"{name}：{latest.isoformat()} 滞后", f"应到日期 {expected.isoformat()}，当前仅到上一交易日")
    return Check("FAIL", f"{name}：{latest.isoformat()} 严重滞后", f"应到日期 {expected.isoformat()}")


def check_freshness(ctx: Dict[str, Any]) -> List[Check]:
    checks: List[Check] = []
    expected = ctx["expectedDay"]

    if ctx["degraded"]:
        checks.append(
            Check(
                "WARN",
                "交易日基准：8765 /health 不可用，使用工作日估算",
                f"应到日期 {expected.isoformat()}；法定节假日可能误报",
            )
        )
    else:
        checks.append(
            Check(
                "OK",
                f"交易日基准：{ctx['tradingDay'].isoformat()}（上一交易日 {ctx['prevTradingDay'].isoformat()}）",
                f"应收盘数据日期 {expected.isoformat()}",
            )
        )

    # ---------- 曲面快照：按交易所统计 ----------
    latest_by_ex: Dict[str, date] = {}
    count_by_ex_date: Dict[Tuple[str, date], int] = {}
    unparsed = 0
    if SURFACE_DIR.is_dir():
        for path in SURFACE_DIR.glob("*.json"):
            m = re.match(r"^([A-Za-z]+)_(\d{8})\.json$", path.name)
            if not m:
                unparsed += 1
                continue
            sym = m.group(1).upper()
            day = parse_ymd(m.group(2))
            if not day:
                unparsed += 1
                continue
            ex = ctx["symbolExchange"].get(sym, "UNKNOWN")
            if ex not in latest_by_ex or day > latest_by_ex[ex]:
                latest_by_ex[ex] = day
            count_by_ex_date[(ex, day)] = count_by_ex_date.get((ex, day), 0) + 1

    expected_exchanges = sorted(set(ctx["symbolExchange"].values()) - {"UNKNOWN"})
    if not expected_exchanges:
        expected_exchanges = sorted(latest_by_ex.keys())

    for ex in expected_exchanges:
        latest = latest_by_ex.get(ex)
        total_syms = sum(1 for v in ctx["symbolExchange"].values() if v == ex)
        if latest is None:
            checks.append(Check("FAIL", f"曲面快照 · {ex}：无任何归档", "检查 surface_snapshots/ 目录"))
            continue
        check = _date_lag_check(f"曲面快照 · {ex}", latest, ctx)
        if total_syms:
            expected_count = count_by_ex_date.get((ex, expected), 0)
            check.detail += f"；期望日 {expected.isoformat()} 覆盖 {expected_count}/{total_syms}"
            expected_marker = SURFACE_DIR / f".eod_{expected.strftime('%Y%m%d')}.done"
            if expected_marker.exists() and expected_count < int(total_syms * 0.8):
                check.level = "WARN"
                check.detail += "（收盘归档覆盖不足）"
        checks.append(check)

    marker_day = expected.strftime("%Y%m%d")
    if ctx["eodDone"]:
        checks.append(Check("OK", f"曲面收盘归档标记 .eod_{marker_day}.done 存在"))
    else:
        level = "WARN" if ctx["now"].time() < EOD_TIME else "FAIL"
        checks.append(
            Check(
                level,
                "曲面收盘归档标记缺失",
                f"期望 .eod_{marker_day}.done；16:30 后由 options_bridge 自动归档",
            )
        )

    # ---------- 仓单 receipt.jsonl：按交易所统计 ----------
    receipt_path = WR_DIR / "receipt.jsonl"
    latest_receipt: Dict[str, date] = {}
    receipt_rows = 0
    receipt_bad = 0
    if receipt_path.is_file():
        try:
            with open(receipt_path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    receipt_rows += 1
                    try:
                        row = json.loads(line)
                    except Exception:
                        receipt_bad += 1
                        continue
                    day = parse_ymd(row.get("d"))
                    ex = str(row.get("ex") or "").upper()
                    if day and ex:
                        if ex not in latest_receipt or day > latest_receipt[ex]:
                            latest_receipt[ex] = day
        except Exception as exc:
            checks.append(Check("FAIL", "仓单缓存 receipt.jsonl 读取失败", str(exc)))

    for ex in EXPECTED_RECEIPT_EXCHANGES:
        latest = latest_receipt.get(ex)
        if latest is None:
            checks.append(Check("FAIL", f"仓单缓存 · {ex}：无记录", "检查 data/ts/wr/receipt.jsonl"))
        else:
            checks.append(_date_lag_check(f"仓单缓存 · {ex}", latest, ctx))

    if receipt_bad:
        checks.append(Check("WARN", f"仓单缓存坏行 {receipt_bad} 行", f"总行数 {receipt_rows}"))

    # ---------- 期限结构 / 仓单 JS 资产 ----------
    try:
        snap = load_js_payload(TS_DIR / "snapshots.js")
        dates = snap.get("dates") or []
        latest = parse_ymd(dates[-1]) if dates else None
        checks.append(_date_lag_check("期限结构 snapshots.js", latest, ctx))
    except Exception as exc:
        checks.append(Check("FAIL", "期限结构 snapshots.js 无法解析", str(exc)))

    try:
        wr = load_js_payload(TS_DIR / "wr.js")
        latest = parse_ymd(wr.get("last"))
        checks.append(_date_lag_check("仓单 wr.js", latest, ctx))
    except Exception as exc:
        checks.append(Check("FAIL", "仓单 wr.js 无法解析", str(exc)))

    # ---------- 资金日度 ----------
    flow_days: List[date] = []
    for path in BASE_DIR.glob("flow_daily_*.json"):
        m = re.search(r"flow_daily_(\d{8})\.json$", path.name)
        if m:
            day = parse_ymd(m.group(1))
            if day:
                flow_days.append(day)
    checks.append(_date_lag_check("资金日度 flow_daily", max(flow_days) if flow_days else None, ctx))

    # ---------- VIX ----------
    vix_days: List[date] = []
    if VIX_DIR.is_dir():
        for path in VIX_DIR.glob("*.jsonl"):
            day = file_date_from_name(path)
            if day:
                vix_days.append(day)
    try:
        latest_payload = load_json(VIX_DIR / "latest_payload.json")
        day = parse_ymd(latest_payload.get("tradingDay"))
        if day:
            vix_days.append(day)
    except Exception:
        pass
    checks.append(_date_lag_check("商品 VIX 快照", max(vix_days) if vix_days else None, ctx, unknown_level="WARN"))

    # ---------- 情绪 ----------
    senti_days: List[date] = []
    if SENTIMENT_DIR.is_dir():
        for path in SENTIMENT_DIR.glob("*.jsonl"):
            m = re.search(r"(?:sentiment_)?(\d{8})\.jsonl$", path.name)
            if m:
                day = parse_ymd(m.group(1))
                if day:
                    senti_days.append(day)
    checks.append(_date_lag_check("市场情绪快照", max(senti_days) if senti_days else None, ctx, unknown_level="WARN"))

    # ---------- 宏观缓存 ----------
    macro_files = list(MACRO_CACHE_DIR.glob("*.json")) if MACRO_CACHE_DIR.is_dir() else []
    if macro_files:
        newest = max(macro_files, key=lambda p: p.stat().st_mtime)
        newest_dt = datetime.fromtimestamp(newest.stat().st_mtime)
        age_days = (ctx["now"] - newest_dt).days
        level = "WARN" if age_days > 10 else "OK"
        checks.append(
            Check(
                level,
                f"宏观缓存最新文件：{newest.name}",
                f"修改时间 {newest_dt.strftime('%Y-%m-%d %H:%M')}，距今 {age_days} 天",
            )
        )
    else:
        checks.append(Check("WARN", "宏观缓存目录为空", str(MACRO_CACHE_DIR)))

    return checks


# ---------------------------------------------------------------------------
# 2. 数据完整性
# ---------------------------------------------------------------------------

def check_integrity(ctx: Dict[str, Any]) -> List[Check]:
    checks: List[Check] = []
    json_errors: List[str] = []
    json_count = 0

    json_files: List[Path] = []
    json_files += list(MACRO_CACHE_DIR.glob("*.json")) if MACRO_CACHE_DIR.is_dir() else []
    json_files += list(TS_DIR.glob("*.json")) if TS_DIR.is_dir() else []
    json_files += list(SURFACE_DIR.glob("*.json")) if SURFACE_DIR.is_dir() else []
    json_files += list(BASE_DIR.glob("flow_daily_*.json"))
    json_files += list(BASE_DIR.glob("flow_cache_*.json"))
    json_files.append(VIX_DIR / "latest_payload.json")
    json_files.append(BASE_DIR / "feishu_config.json")

    for path in sorted(set(json_files)):
        if not path.is_file():
            continue
        json_count += 1
        try:
            if path.stat().st_size == 0:
                json_errors.append(f"{path.name}: 零字节")
                continue
            load_json(path)
        except Exception as exc:
            json_errors.append(f"{path.name}: {str(exc)[:160]}")

    if json_errors:
        checks.append(
            Check(
                "FAIL",
                f"JSON 损坏 {len(json_errors)} 个（共检查 {json_count} 个）",
                "\n".join(json_errors[:12]) + ("\n…" if len(json_errors) > 12 else ""),
            )
        )
    else:
        checks.append(Check("OK", f"JSON 完整性：{json_count} 个文件全部可解析"))

    # ---------- JS 数据载荷 ----------
    js_payloads = [
        ("snapshots.js", TS_DIR / "snapshots.js"),
        ("wr.js", TS_DIR / "wr.js"),
        ("analysis.js", TS_DIR / "analysis.js"),
        ("basis.js", TS_DIR / "basis.js"),
        ("delivery_match.js", TS_DIR / "delivery_match.js"),
    ]
    parsed_js: Dict[str, Any] = {}
    js_errors: List[str] = []
    for name, path in js_payloads:
        if not path.is_file():
            js_errors.append(f"{name}: 文件不存在")
            continue
        try:
            parsed_js[name] = load_js_payload(path)
        except Exception as exc:
            js_errors.append(f"{name}: {str(exc)[:160]}")
    if js_errors:
        checks.append(Check("FAIL", "JS 数据载荷损坏", "\n".join(js_errors)))
    else:
        checks.append(Check("OK", "JS 数据载荷：5 个文件全部可解析"))

    # ---------- JSONL 坏行 ----------
    jsonl_errors: List[str] = []
    for name in ("receipt.jsonl", "delivery.jsonl", "efp.jsonl"):
        path = WR_DIR / name
        if not path.is_file():
            jsonl_errors.append(f"{name}: 文件不存在")
            continue
        good, bad, first_bad = scan_jsonl(path)
        if bad:
            jsonl_errors.append(f"{name}: {bad} 坏行 / {good} 有效行；{first_bad}")
    # 仅检查最新一天的 VIX / 情绪文件，避免全量扫描过慢
    for folder, pattern in ((VIX_DIR, "*.jsonl"), (SENTIMENT_DIR, "*.jsonl")):
        if not folder.is_dir():
            continue
        files = sorted(folder.glob(pattern))
        if not files:
            continue
        path = files[-1]
        good, bad, first_bad = scan_jsonl(path)
        if bad:
            jsonl_errors.append(f"{path.name}: {bad} 坏行 / {good} 有效行；{first_bad}")
    if jsonl_errors:
        checks.append(Check("WARN", "JSONL 存在异常", "\n".join(jsonl_errors)))
    else:
        checks.append(Check("OK", "JSONL 逐行解析正常（仓单/交割/期转现 + 最新 VIX/情绪）"))

    # ---------- 品种数量 ----------
    snap = parsed_js.get("snapshots.js")
    if isinstance(snap, dict):
        count = len(snap.get("products") or {})
        expected_count = None
        try:
            meta = load_json(TS_DIR / "meta.json")
            expected_count = (meta.get("stats") or {}).get("products")
        except Exception:
            pass
        if expected_count and count < int(expected_count * 0.8):
            checks.append(Check("FAIL", f"snapshots.js 品种数量异常缩水：{count}/{expected_count}"))
        elif expected_count and count < int(expected_count * 0.95):
            checks.append(Check("WARN", f"snapshots.js 品种数量偏少：{count}/{expected_count}"))
        else:
            checks.append(Check("OK", f"snapshots.js 品种数量：{count}" + (f"（meta 期望 {expected_count}）" if expected_count else "")))

    wr = parsed_js.get("wr.js")
    if isinstance(wr, dict):
        count = len(wr.get("p") or {})
        level = "OK" if count >= 65 else ("WARN" if count >= 60 else "FAIL")
        checks.append(Check(level, f"wr.js 品种数量：{count}", "硬性下限 60，正常基线约 73"))

    # 资金缓存品种数
    flow_files = sorted(BASE_DIR.glob("flow_cache_*.json"))
    if flow_files:
        try:
            flow = load_json(flow_files[-1])
            count = len(flow.get("symbols") or {})
            expected_flow = ctx.get("symbolCount") or 63
            level = "OK" if count >= int(expected_flow * 0.9) else "WARN"
            checks.append(Check(level, f"资金缓存品种数量：{count}/{expected_flow}", flow_files[-1].name))
        except Exception as exc:
            checks.append(Check("FAIL", "最新资金缓存无法解析", str(exc)))

    # 曲面当日覆盖
    if ctx.get("expectedDay"):
        expected = ctx["expectedDay"].strftime("%Y%m%d")
        expected_syms = len(ctx.get("symbolExchange") or {})
        got = len(list(SURFACE_DIR.glob(f"*_{expected}.json"))) if SURFACE_DIR.is_dir() else 0
        if expected_syms and got < int(expected_syms * 0.5):
            checks.append(
                Check(
                    "WARN",
                    f"曲面 {ctx['expectedDay'].isoformat()} 覆盖偏少：{got}/{expected_syms}",
                    "盘中仅打开过的品种会有快照；收盘归档后应覆盖全部品种",
                )
            )

    return checks


# ---------------------------------------------------------------------------
# 3. 接口冒烟测试
# ---------------------------------------------------------------------------

@dataclass
class ApiSpec:
    service: str
    name: str
    url: str
    timeout: float
    validator: Callable[[Any], bool]


def _v_symbols(d: Any) -> bool:
    return isinstance(d, dict) and isinstance(d.get("symbols"), list) and len(d["symbols"]) >= 50


def _v_surface(d: Any) -> bool:
    return isinstance(d, dict) and isinstance(d.get("expiries"), list) and len(d["expiries"]) > 0


def _v_vix(d: Any) -> bool:
    return isinstance(d, dict) and "ready" in d and "tradingDay" in d


def _v_term(d: Any) -> bool:
    return isinstance(d, dict) and bool(d.get("ok")) and isinstance(d.get("contracts"), list) and len(d["contracts"]) > 0


def _v_warehouse(d: Any) -> bool:
    return isinstance(d, dict) and bool(d.get("ok")) and isinstance(d.get("history"), list) and len(d["history"]) > 0


def _v_delivery(d: Any) -> bool:
    return isinstance(d, dict) and bool(d.get("ok")) and isinstance(d.get("items"), list)


def _v_snapshot_list(d: Any) -> bool:
    return isinstance(d, dict) and isinstance(d.get("files"), list) and isinstance(d.get("total"), int)


def _v_advisor_scan(d: Any) -> bool:
    return isinstance(d, dict) and bool(d.get("ok")) and isinstance(d.get("opportunities"), list)


def _v_advisor_review(d: Any) -> bool:
    return isinstance(d, dict) and bool(d.get("ok"))


def _v_flow_health(d: Any) -> bool:
    return isinstance(d, dict) and d.get("status") == "ok" and "symbolCount" in d


def _v_flow(d: Any) -> bool:
    return (
        isinstance(d, dict)
        and isinstance(d.get("timestamps"), list)
        and isinstance(d.get("symbols"), (list, dict))
        and isinstance(d.get("kpi"), dict)
    )


def _v_sentiment(d: Any) -> bool:
    return isinstance(d, dict) and "ready" in d and "regime" in d


def _v_flow_daily(d: Any) -> bool:
    return isinstance(d, dict) and isinstance(d.get("days"), list) and int(d.get("schemaVersion") or 0) == 2


def _v_macro_health(d: Any) -> bool:
    return isinstance(d, dict) and d.get("status") == "ok"


def _v_macro_overview(d: Any) -> bool:
    return isinstance(d, dict) and isinstance(d.get("kpis"), dict) and len(d["kpis"]) > 0


def _v_macro_rates(d: Any) -> bool:
    return isinstance(d, dict) and isinstance(d.get("tenors"), list) and isinstance(d.get("current"), list)


def _v_macro_credit(d: Any) -> bool:
    return isinstance(d, dict) and isinstance(d.get("buckets"), list)


def _v_macro_fed(d: Any) -> bool:
    return isinstance(d, dict) and ("fomcMeetings" in d or "dxySeries" in d)


def _v_macro_inventory(d: Any) -> bool:
    return isinstance(d, dict) and isinstance(d.get("industries"), list)


API_SPECS: List[ApiSpec] = [
    ApiSpec("8765", "GET /health", f"{OPT_BASE}/health", 10, lambda d: d.get("status") == "ok"),
    ApiSpec("8765", "GET /api/symbols", f"{OPT_BASE}/api/symbols", 20, _v_symbols),
    ApiSpec("8765", "GET /api/surface?symbol=P", f"{OPT_BASE}/api/surface?symbol=P&nocache=false&timeMode=trading", 60, _v_surface),
    ApiSpec("8765", "GET /api/vix", f"{OPT_BASE}/api/vix", 20, _v_vix),
    ApiSpec("8765", "GET /api/term-struct?symbol=P", f"{OPT_BASE}/api/term-struct?symbol=P&history_days=20", 60, _v_term),
    ApiSpec("8765", "GET /api/warehouse?symbol=P", f"{OPT_BASE}/api/warehouse?symbol=P&days=20", 30, _v_warehouse),
    ApiSpec("8765", "GET /api/delivery-match?symbol=SI", f"{OPT_BASE}/api/delivery-match?symbol=SI", 30, _v_delivery),
    ApiSpec("8765", "GET /api/snapshots/list?symbol=P", f"{OPT_BASE}/api/snapshots/list?symbol=P", 15, _v_snapshot_list),
    ApiSpec("8765", "GET /api/advisor/scan", f"{OPT_BASE}/api/advisor/scan", 120, _v_advisor_scan),
    ApiSpec("8765", "GET /api/advisor/review/status", f"{OPT_BASE}/api/advisor/review/status", 20, _v_advisor_review),
    ApiSpec("8766", "GET /health", f"{FLOW_BASE}/health", 10, _v_flow_health),
    ApiSpec(
        "8766",
        "GET /api/flow",
        f"{FLOW_BASE}/api/flow?granularity=5&metric=deposit2x&session=full&includeApprox=false",
        30,
        _v_flow,
    ),
    ApiSpec("8766", "GET /api/sentiment", f"{FLOW_BASE}/api/sentiment", 30, _v_sentiment),
    ApiSpec("8766", "GET /api/flow/daily", f"{FLOW_BASE}/api/flow/daily?metric=deposit2x&includeApprox=false&limit=5", 30, _v_flow_daily),
    ApiSpec("8767", "GET /health", f"{MACRO_BASE}/health", 10, _v_macro_health),
    ApiSpec("8767", "GET /api/macro/overview", f"{MACRO_BASE}/api/macro/overview?compare=1M", 45, _v_macro_overview),
    ApiSpec("8767", "GET /api/macro/rates", f"{MACRO_BASE}/api/macro/rates?compare=1M", 45, _v_macro_rates),
    ApiSpec("8767", "GET /api/macro/credit", f"{MACRO_BASE}/api/macro/credit?compare=1M", 45, _v_macro_credit),
    ApiSpec("8767", "GET /api/macro/fed", f"{MACRO_BASE}/api/macro/fed", 45, _v_macro_fed),
    ApiSpec("8767", "GET /api/macro/inventory", f"{MACRO_BASE}/api/macro/inventory?mode=real", 45, _v_macro_inventory),
]


def check_smoke() -> List[Check]:
    checks: List[Check] = []
    service_offline: Dict[str, str] = {}

    for spec in API_SPECS:
        if spec.service in service_offline:
            checks.append(Check("FAIL", f"{spec.service} {spec.name}: 服务未启动", service_offline[spec.service]))
            continue

        result = probe_json(spec.url, timeout=spec.timeout)
        elapsed = result.get("elapsedMs", 0)
        if not result.get("ok"):
            err = str(result.get("error") or "")
            checks.append(Check("FAIL", f"{spec.service} {spec.name}", f"{err}（{elapsed}ms）"))
            if any(text in err.lower() for text in ("refused", "actively refused", "10061", "connection")):
                service_offline[spec.service] = err
            continue

        data = result.get("data")
        try:
            valid = bool(spec.validator(data))
        except Exception as exc:
            valid = False
            result["error"] = f"structure check raised: {exc}"
        if valid:
            checks.append(Check("OK", f"{spec.service} {spec.name}", f"HTTP 200 · {elapsed}ms"))
        else:
            extra = result.get("error") or "返回结构不符合预期"
            checks.append(Check("FAIL", f"{spec.service} {spec.name}", f"HTTP 200 但{extra} · {elapsed}ms"))

    return checks


# ---------------------------------------------------------------------------
# 5. 五所官方 EOD 同步 / 门禁 / 全库异常
# ---------------------------------------------------------------------------

def check_exchange_eod(ctx: Dict[str, Any]) -> List[Check]:
    checks: List[Check] = []
    if store is None:
        return [Check("FAIL", "SSOT 模块不可用", "core_common.exchange_store 导入失败")]
    if not store.DB_PATH.is_file():
        return [Check("FAIL", "SSOT 数据库不存在", str(store.DB_PATH))]

    try:
        conn = store.connect(readonly=True)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "exchange_daily_quotes" not in tables or "exchange_sync_status" not in tables:
                return [Check("FAIL", "SSOT 表未建立", "exchange_daily_quotes / exchange_sync_status 缺失")]
            latest = store.latest_completed_dates(conn)
            status_rows: Dict[str, dict] = {}
            for ex in store.EXCHANGES:
                row = conn.execute(
                    "SELECT * FROM exchange_sync_status WHERE exchange=? "
                    "ORDER BY trade_date DESC LIMIT 1",
                    (ex,),
                ).fetchone()
                if row:
                    status_rows[ex] = dict(row)
            expected: date = ctx["expectedDay"]
            expected_iso = expected.isoformat()
            prev_iso = ctx["prevTradingDay"].isoformat() if ctx.get("prevTradingDay") else None
            late = ctx["now"].time() >= dtime(20, 30)
            pending: Dict[str, str] = {}

            for ex in store.EXCHANGES:
                last = latest.get(ex)
                st = status_rows.get(ex) or {}
                if st and st.get("status") not in ("completed", "migrated"):
                    pending[ex] = f"{st.get('trade_date')}:{st.get('status')}"
                if not last:
                    checks.append(Check("FAIL", f"官方 EOD · {ex}：无已完成数据", "检查 sync_exchange_history.py"))
                    continue
                if last >= expected_iso:
                    checks.append(Check("OK", f"官方 EOD · {ex}：{last}", f"应到 {expected_iso}"))
                elif prev_iso and last >= prev_iso:
                    checks.append(Check("WARN", f"官方 EOD · {ex}：{last} 滞后", f"应到 {expected_iso}"))
                else:
                    checks.append(Check(
                        "FAIL" if late else "WARN",
                        f"官方 EOD · {ex}：{last} 严重滞后",
                        f"应到 {expected_iso}；20:30 后仍缺失将触发飞书告警",
                    ))

                # 合约数相对近 20 日中位数
                median, sample = store.contract_count_median(conn, ex, last)
                st_last = conn.execute(
                    "SELECT contract_count, settle_nonnull_ratio, oi_eq_vol_ratio, error "
                    "FROM exchange_sync_status WHERE exchange=? AND trade_date=?",
                    (ex, last),
                ).fetchone()
                cnt = st_last["contract_count"] if st_last else None
                if median and cnt and cnt < median * store.READY_CONTRACT_RATIO:
                    checks.append(Check(
                        "WARN",
                        f"合约数异常 · {ex}：{cnt} < 80% × 中位数 {median:.1f}",
                        f"样本 {len(sample)} 日；最近日期 {last}",
                    ))

                # 最近 30 个交易日缺口
                if cal is not None:
                    start = (expected - timedelta(days=50)).isoformat()
                    rows = conn.execute(
                        "SELECT trade_date FROM exchange_sync_status "
                        "WHERE exchange=? AND status IN ('completed','migrated') AND trade_date BETWEEN ? AND ?",
                        (ex, start, expected_iso),
                    ).fetchall()
                    have = {str(r[0]) for r in rows}
                    want = [d.isoformat() for d in cal.list_trading_days(start, expected_iso)]
                    missing = [d for d in want if d not in have]
                    if missing:
                        checks.append(Check(
                            "WARN",
                            f"交易日缺口 · {ex}：{len(missing)} 日",
                            "最近缺口 " + ", ".join(missing[-5:]),
                        ))

            # 全库 OI == Volume 扫描（最新已完成日期）
            target = max(latest.values()) if latest else expected_iso
            row = conn.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN volume > 0 AND oi = volume THEN 1 ELSE 0 END) AS anom "
                "FROM exchange_daily_quotes WHERE trade_date=?",
                (target,),
            ).fetchone()
            total = int(row["total"] or 0) if row else 0
            anom = int(row["anom"] or 0) if row else 0
            ratio = (anom / total) if total else 0.0
            if total:
                checks.append(Check(
                    "FAIL" if ratio >= store.READY_OI_VOL_RATIO else "OK",
                    f"全库 OI==Volume 异常扫描：{ratio:.3%}",
                    f"{anom}/{total} 行 · 阈值 {store.READY_OI_VOL_RATIO:.0%} · 日期 {target}",
                ))

            # DTE 来源构成（远月合约月末估算占比过高时提示）
            if total:
                dte_rows = conn.execute(
                    "SELECT COALESCE(dte_source,'unknown') AS src, COUNT(*) AS n "
                    "FROM exchange_daily_quotes WHERE trade_date=? GROUP BY src",
                    (target,),
                ).fetchall()
                dte_map = {str(r["src"]): int(r["n"]) for r in dte_rows}
                est = dte_map.get("estimate_month_end", 0)
                default_rule = dte_map.get("default_rule_estimate", 0)
                dte_warn = (est / max(1, total) > 0.05) or (default_rule / max(1, total) > 0.50)
                checks.append(Check(
                    "WARN" if dte_warn else "OK",
                    f"DTE 来源：{dte_map}",
                    f"month_end估算 {est/max(1,total):.1%} · 默认规则估算 {default_rule/max(1,total):.1%}；"
                    "carry_forward=前日递推，product_rule=历史反推规则，explicit=历史明确到期日",
                ))

            if pending:
                checks.append(Check(
                    "FAIL" if late else "WARN",
                    f"官方 EOD 未就绪交易所：{len(pending)}",
                    json.dumps(pending, ensure_ascii=False),
                ))
        finally:
            conn.close()
    except Exception as exc:
        checks.append(Check("FAIL", "官方 EOD 检查失败", f"{type(exc).__name__}: {exc}"))
    return checks


# ---------------------------------------------------------------------------
# 6. 核心金融口径 Golden Tests
# ---------------------------------------------------------------------------

def check_golden() -> List[Check]:
    script = BASE_DIR / "maintenance" / "golden_tests.py"
    if not script.is_file():
        return [Check("FAIL", "Golden Tests 脚本缺失", str(script))]
    out = LOG_DIR / "golden_latest.json"
    try:
        res = subprocess.run(
            [sys.executable, str(script), "--json-out", str(out)],
            cwd=str(BASE_DIR), capture_output=True, text=True, timeout=240,
        )
        if not out.is_file():
            return [Check("FAIL", "Golden Tests 未产出 JSON",
                          (res.stderr or res.stdout or "")[-500:])]
        data = json.loads(out.read_text(encoding="utf-8"))
        checks = []
        for c in data.get("checks") or []:
            if c.get("ok"):
                level = "OK"
            elif c.get("level") == "WARN":
                level = "WARN"
            else:
                level = "FAIL"
            checks.append(Check(level, f"Golden · {c.get('name')}", str(c.get("detail") or "")))
        if not checks:
            checks.append(Check("FAIL", "Golden Tests 结果为空", str(out)))
        return checks
    except subprocess.TimeoutExpired:
        return [Check("FAIL", "Golden Tests 超时（240s）", str(script))]
    except Exception as exc:
        return [Check("FAIL", "Golden Tests 执行失败", f"{type(exc).__name__}: {exc}")]


# ---------------------------------------------------------------------------
# 4. 归档状态
# ---------------------------------------------------------------------------

def check_archive(ctx: Dict[str, Any]) -> List[Check]:
    checks: List[Check] = []
    today = date.today()
    check_day = ctx.get("expectedDay") or today
    day_dir = ARCHIVE_DIR / check_day.strftime("%Y-%m") / check_day.isoformat()
    manifest_path = day_dir / "manifest.json"

    if manifest_path.is_file():
        try:
            manifest = load_json(manifest_path)
            file_count = int(manifest.get("fileCount") or 0)
            total_bytes = int(manifest.get("totalBytes") or 0)
            if manifest.get("ok", True) is False:
                checks.append(
                    Check(
                        "FAIL",
                        "最近应归档日归档不完整",
                        f"manifest.ok=false · errors={manifest.get('errors')} · {manifest_path}",
                    )
                )
            elif file_count > 0:
                checks.append(
                    Check(
                        "OK",
                        f"最近应归档日已生成：{check_day.isoformat()}",
                        f"{file_count} 个文件 · {total_bytes / 1024 / 1024:.2f} MB · {day_dir}",
                    )
                )
            else:
                checks.append(Check("FAIL", "归档 manifest 为空", str(manifest_path)))
        except Exception as exc:
            checks.append(Check("FAIL", "归档 manifest 无法解析", str(exc)))
    else:
        if today.weekday() >= 5 and check_day != today:
            checks.append(Check("WARN", "今日为周末，检查最近收盘日归档", f"期望目录 {day_dir}"))
        elif check_day == today and ctx["now"].time() < EOD_TIME:
            checks.append(Check("WARN", "尚未到归档时点（16:30）", f"期望目录 {day_dir}"))
        else:
            checks.append(
                Check(
                    "FAIL",
                    "最近应归档日归档缺失",
                    f"期望 {manifest_path}\n修复：python maintenance/safe_io.py archive --date {check_day.isoformat()}",
                )
            )

    # 归档总量与超期检查
    archive_days: List[date] = []
    total_bytes = 0
    stale_days: List[str] = []
    if ARCHIVE_DIR.is_dir():
        cutoff = today - timedelta(days=90)
        for manifest in ARCHIVE_DIR.glob("*/*/manifest.json"):
            day = parse_ymd(manifest.parent.name)
            if not day:
                continue
            archive_days.append(day)
            try:
                m = load_json(manifest)
                total_bytes += int(m.get("totalBytes") or 0)
            except Exception:
                pass
            if day < cutoff:
                stale_days.append(manifest.parent.name)

    if archive_days:
        checks.append(
            Check(
                "OK",
                f"归档目录：{len(archive_days)} 天",
                f"最新 {max(archive_days).isoformat()} · 估算 {total_bytes / 1024 / 1024:.1f} MB",
            )
        )
    else:
        checks.append(Check("INFO", "归档目录尚无历史归档"))

    if stale_days:
        checks.append(
            Check(
                "WARN",
                f"存在超过 90 天的归档 {len(stale_days)} 个",
                "运行 python maintenance/safe_io.py archive 可自动清理",
            )
        )

    return checks


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def _configure_stdout() -> None:
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(str(tmp), str(path))
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass


def _save_json_atomic(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if atomic_save_json is not None and make_validator is not None:
        try:
            if atomic_save_json(
                path,
                payload,
                validator=make_validator(required_keys=("generatedAt", "summary", "checks")),
            ):
                return
        except Exception:
            pass
    _write_text_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="商品量化工作台 · 一键巡检")
    parser.add_argument("--log-out", default="", help="同时把可读报告写入指定文本日志")
    parser.add_argument("--json-out", default="", help="把结构化巡检结果写入指定 JSON")
    parser.add_argument("--alert", action="store_true", help="失败项推送飞书运维告警（2 小时冷却去重）")
    args = parser.parse_args(argv)

    _configure_stdout()
    started = time.time()
    now = datetime.now()
    lines: List[str] = []

    def emit(line: str = "") -> None:
        print(line)
        lines.append(line)

    emit("=" * 78)
    emit("  商品量化工作台 · 一键巡检报告")
    emit(f"  时间：{now.strftime('%Y-%m-%d %H:%M:%S')} · 目录：{BASE_DIR}")
    emit("=" * 78)

    ctx = build_context()
    report = Report()

    section("数据新鲜度（交易所 / 缓存 / 归档日期）", 1, 6, lines)
    for check in check_freshness(ctx):
        report.checks.append(check)
        print_check(check, lines)

    section("数据完整性（JSON / JSONL / 品种数量）", 2, 6, lines)
    for check in check_integrity(ctx):
        report.checks.append(check)
        print_check(check, lines)

    section("接口冒烟测试（8765 / 8766 / 8767）", 3, 6, lines)
    for check in check_smoke():
        report.checks.append(check)
        print_check(check, lines)

    section("归档状态（data/archive）", 4, 6, lines)
    for check in check_archive(ctx):
        report.checks.append(check)
        print_check(check, lines)

    section("五所官方 EOD 同步 / 门禁 / 全库异常", 5, 6, lines)
    for check in check_exchange_eod(ctx):
        report.checks.append(check)
        print_check(check, lines)

    section("核心金融口径 Golden Tests", 6, 6, lines)
    for check in check_golden():
        report.checks.append(check)
        print_check(check, lines)

    alert_results: Dict[str, Any] = {}
    if args.alert and ops_alert is not None:
        for service in ("8765", "8766", "8767"):
            svc_fails = [
                c for c in report.checks
                if c.title.startswith(service + " ") and c.level == "FAIL"
            ]
            try:
                alert_results[service] = ops_alert.maybe_alert_service(
                    service, not svc_fails,
                    "; ".join(c.title for c in svc_fails[:3]) or "ok",
                )
            except Exception as exc:
                alert_results[service] = {"error": f"{type(exc).__name__}: {exc}"}
        if now.time() >= dtime(20, 30) and store is not None:
            try:
                pending: Dict[str, str] = {}
                conn = store.connect(readonly=True)
                try:
                    rows = conn.execute(
                        "SELECT exchange, status FROM exchange_sync_status WHERE trade_date=?",
                        (ctx["expectedDay"].isoformat(),),
                    ).fetchall()
                finally:
                    conn.close()
                got = {str(r["exchange"]): str(r["status"]) for r in rows}
                for ex in store.EXCHANGES:
                    st = got.get(ex)
                    if st not in ("completed", "migrated"):
                        pending[ex] = st or "missing"
                if pending:
                    alert_results["exchangeEod"] = ops_alert.exchange_not_ready_alert(
                        pending, ctx["expectedDay"].isoformat(),
                    )
            except Exception as exc:
                alert_results["exchangeEod"] = {"error": f"{type(exc).__name__}: {exc}"}

    elapsed = time.time() - started
    ok = report.count("OK")
    warn = report.count("WARN")
    fail = report.count("FAIL")
    info = report.count("INFO")

    emit()
    emit("=" * 78)
    emit(f"  汇总：✅ {ok} · ⚠️ {warn} · ❌ {fail} · ℹ️ {info} · 耗时 {elapsed:.1f}s")
    if fail:
        emit("  结论：存在致命问题，请按上方 ❌ 项修复。")
    elif warn:
        emit("  结论：核心功能可用，但存在告警项，建议查看 ⚠️。")
    else:
        emit("  结论：全部检查通过。")
    emit("=" * 78)

    exit_code = 0 if fail == 0 else 1
    if args.log_out:
        try:
            _write_text_atomic(Path(args.log_out), "\n".join(lines) + "\n")
        except Exception as exc:
            print(f"[巡检] 写入日志失败: {exc}")
    if args.json_out:
        payload = {
            "generatedAt": now.strftime("%Y-%m-%d %H:%M:%S"),
            "dir": str(BASE_DIR),
            "elapsedSec": round(elapsed, 2),
            "ok": fail == 0,
            "exitCode": exit_code,
            "inlineWarnings": warn > 0,
            "summary": {"ok": ok, "warn": warn, "fail": fail, "info": info},
            "checks": [
                {"level": c.level, "title": c.title, "detail": c.detail}
                for c in report.checks
            ],
            "alerts": alert_results,
            "logFile": args.log_out or "",
        }
        try:
            _save_json_atomic(Path(args.json_out), payload)
        except Exception as exc:
            print(f"[巡检] 写入 JSON 失败: {exc}")

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
