# -*- coding: utf-8 -*-
"""五所期权历史日行情下载器（EOD，2024-12-02 起）。

数据来源（全部为交易所官方口径）：
  SHFE  https://www.shfe.com.cn/data/tradedata/option/dailydata/kxYYYYMMDD.dat
  INE   https://www.ine.cn/data/tradedata/option/dailydata/kxYYYYMMDD.dat
  CZCE  http://www.czce.com.cn/cn/DFSStaticFiles/Option/YYYY/YYYYMMDD/OptionDataDaily.txt
  DCE   官方鉴权 API dayQuotes（tradeType=2）
  GFEX  http://www.gfex.com.cn/u/interfacesWebTiDayQuotes/loadList（trade_type=1）

输出：
  data/opt_hist/YYYYMMDD/{SHFE,INE,CZCE,DCE,GFEX}.json.gz
  data/opt_hist/YYYYMMDD/_manifest.json
  data/opt_hist/_checkpoint.json

统一行字段：
  exchange, symbol, contract, exp(4位YYMM), cp, strike, trade_date,
  close, settle, prev_settle, oi, volume, oi_chg, delta, underlying, source

设计约束：
- 只采集 instrument_master 中已支持的 63 个期权品种；未知品种（如 ZC/PT/PD/LI）跳过。
- SHFE 文件同时包含 INE 品种（sc/bc/lu/nr），按品种归属交易所，INE 官方文件优先。
- 价格缺失保留 null，不伪造；成交量/持仓量缺失保留 null。
- 所有落盘走 maintenance/safe_io.atomic_save_bytes / atomic_save_json。

用法：
  python maintenance/opt_hist_download.py --start 2024-12-02 --end 2026-12-07
  python maintenance/opt_hist_download.py --date 2026-12-07 --force
  python maintenance/opt_hist_download.py --start 2024-12-02 --end 2024-12-31 --exchange SHFE,CZCE
  python maintenance/opt_hist_download.py --retry-failed
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import random
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core_common import instrument_master as im  # noqa: E402
from core_common import trading_calendar as cal  # noqa: E402
from maintenance import safe_io  # noqa: E402

DATA_DIR = BASE_DIR / "data" / "opt_hist"
CHECKPOINT_PATH = DATA_DIR / "_checkpoint.json"
LOG_DIR = BASE_DIR / "logs"
LOG_PATH = LOG_DIR / "opt_hist_download.log"

EXCHANGES = ("SHFE", "INE", "CZCE", "DCE", "GFEX")

SHFE_URL = "https://www.shfe.com.cn/data/tradedata/option/dailydata/kx{day}.dat"
INE_URL = "https://www.ine.cn/data/tradedata/option/dailydata/kx{day}.dat"
CZCE_URL = "http://www.czce.com.cn/cn/DFSStaticFiles/Option/{year}/{day}/OptionDataDaily.txt"
GFEX_URL = "http://www.gfex.com.cn/u/interfacesWebTiDayQuotes/loadList"

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
HTTP_TIMEOUT = 40
MAX_ATTEMPTS = 3

# 63 个期权品种的交易所归属（来自 instrument_master，禁止在下载器里另立清单）
ALLOWED: Dict[str, set] = {}
for _sym, _name, _ex, _mult, _style in im.OPTION_PRODUCTS:
    ALLOWED.setdefault(_ex, set()).add(_sym)
INE_SYMBOLS = ALLOWED.get("INE", set())

_CONTRACT_RE = re.compile(r"^([A-Z]{1,2})(\d{3,4})([CP])(\d+(?:\.\d+)?)$")


class FetchError(Exception):
    """抓取/解析失败；kind 用于区分可重试与不可重试。"""

    def __init__(self, message: str, kind: str = "fetch"):
        super().__init__(message)
        self.kind = kind


class EmptyData(Exception):
    """该交易所当日无数据（未上市/未发布/非交易日），不是错误。"""


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _configure_stdout() -> None:
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


class Logger:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, msg: str, level: str = "INFO") -> None:
        line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [{level}] {msg}"
        with self._lock:
            print(line, flush=True)
            try:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception:
                pass


def _f(v: Any) -> Optional[float]:
    if v is None:
        return None
    s = str(v).strip().replace(",", "")
    if s in ("", "-", "--", "None", "null"):
        return None
    try:
        x = float(s)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _i(v: Any) -> Optional[int]:
    x = _f(v)
    if x is None:
        return None
    try:
        return int(round(x))
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_contract(raw: Any, exchange: str, day: str) -> Optional[Tuple[str, str, str, float, str]]:
    """解析合约 -> (symbol, exp4, cp, strike, normalized_contract)。"""
    s = re.sub(r"[\s\-_]", "", str(raw or "")).upper()
    m = _CONTRACT_RE.match(s)
    if not m:
        return None
    sym, exp_raw, cp, strike_s = m.groups()
    if len(exp_raw) == 3:
        exp = im.normalize_czce_code(exp_raw, day)
    else:
        exp = exp_raw
    if not exp or len(exp) != 4:
        return None
    strike = _f(strike_s)
    if strike is None or strike <= 0:
        return None
    return sym, exp, cp, strike, f"{sym}{exp}{cp}{strike_s}"


def _make_row(
    exchange: str,
    sym: str,
    exp: str,
    cp: str,
    strike: float,
    contract: str,
    day: str,
    close: Optional[float],
    settle: Optional[float],
    prev_settle: Optional[float],
    oi: Optional[int],
    volume: Optional[int],
    oi_chg: Optional[int],
    delta: Optional[float],
    underlying: str,
    source: str,
) -> dict:
    return {
        "exchange": exchange,
        "symbol": sym,
        "contract": contract,
        "exp": exp,
        "cp": cp,
        "strike": strike,
        "trade_date": day,
        "close": close,
        "settle": settle,
        "prev_settle": prev_settle,
        "oi": oi,
        "volume": volume,
        "oi_chg": oi_chg,
        "delta": delta,
        "underlying": underlying,
        "source": source,
    }


def _session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False
    s.headers.update({"User-Agent": UA})
    return s


def _retry(fn, label: str, log: Logger):
    last: Optional[Exception] = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return fn()
        except EmptyData:
            raise
        except Exception as exc:  # noqa: BLE001
            last = exc
            if isinstance(exc, FetchError) and exc.kind in ("schema", "auth"):
                break
            if attempt >= MAX_ATTEMPTS:
                break
            delay = min(8.0, 1.2 * (2 ** (attempt - 1))) + random.uniform(0, 0.4)
            log.log(f"{label} 第 {attempt}/{MAX_ATTEMPTS} 次失败: {exc!r}；{delay:.2f}s 后重试", "WARN")
            time.sleep(delay)
    raise FetchError(f"{label} 重试失败: {last!r}", kind="network")


def _http_get_bytes(session: requests.Session, url: str) -> bytes:
    resp = session.get(url, timeout=HTTP_TIMEOUT)
    if resp.status_code == 404:
        raise EmptyData(url)
    if resp.status_code != 200:
        raise FetchError(f"HTTP {resp.status_code} {url}", kind="http")
    return resp.content


def _http_get_json(session: requests.Session, url: str) -> dict:
    raw = _http_get_bytes(session, url)
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except Exception as exc:
        raise FetchError(f"JSON 解析失败 {url}: {exc}", kind="parse") from exc


# ---------------------------------------------------------------------------
# 五所解析器
# ---------------------------------------------------------------------------

def parse_shfe_payload(obj: dict, day: str, log: Logger) -> Tuple[List[dict], dict]:
    items = obj.get("o_curinstrument")
    if not isinstance(items, list):
        raise FetchError("SHFE 缺少 o_curinstrument", kind="schema")
    rows: List[dict] = []
    seen = set()
    for r in items:
        cid = str(r.get("INSTRUMENTID") or "").strip()
        if not cid:
            continue
        sym = str(r.get("PRODUCTGROUPID") or "").strip().lower().upper()
        if not sym:
            continue
        exch = "INE" if sym in INE_SYMBOLS else "SHFE"
        if sym not in ALLOWED.get(exch, set()):
            continue
        pc = _parse_contract(cid, exch, day)
        if not pc:
            continue
        sym_p, exp, cp, strike, contract = pc
        if (exch, contract) in seen:
            continue
        seen.add((exch, contract))
        underlying = str(r.get("UNDERLYINGINSTRID") or "").strip().upper() or f"{sym}{exp}"
        rows.append(_make_row(
            exch, sym_p, exp, cp, strike, contract, day,
            _f(r.get("CLOSEPRICE")), _f(r.get("SETTLEMENTPRICE")), _f(r.get("PRESETTLEMENTPRICE")),
            _i(r.get("OPENINTEREST")), _i(r.get("VOLUME")), _i(r.get("OPENINTERESTCHG")),
            _f(r.get("DELTA")), underlying, "shfe_option_kx" if exch == "SHFE" else "ine_option_kx",
        ))
    return rows, {"schemaOk": True, "rawRows": len(items)}


def parse_czce_text(raw: bytes, day: str, log: Logger) -> Tuple[List[dict], dict]:
    text = None
    for enc in ("utf-8-sig", "gbk"):
        try:
            text = raw.decode(enc)
            break
        except Exception:
            continue
    if text is None:
        raise FetchError("CZCE 文件编码无法识别（utf-8/gbk 均失败）", kind="schema")

    lines = text.splitlines()
    header_ok = any(("DELTA" in ln and "持仓量" in ln) for ln in lines[:6])
    if not header_ok:
        raise FetchError("CZCE 表头漂移：未找到 DELTA / 持仓量 列", kind="schema")

    rows: List[dict] = []
    seen = set()
    for line in lines:
        if "|" not in line:
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 16:
            continue
        pc = _parse_contract(parts[0], "CZCE", day)
        if not pc:
            continue
        sym, exp, cp, strike, contract = pc
        if sym not in ALLOWED.get("CZCE", set()):
            continue
        if contract in seen:
            continue
        seen.add(contract)
        rows.append(_make_row(
            "CZCE", sym, exp, cp, strike, contract, day,
            _f(parts[5]), _f(parts[6]), _f(parts[1]),
            _i(parts[10]), _i(parts[9]), _i(parts[11]),
            _f(parts[13]), f"{sym}{exp}", "czce_option_txt",
        ))
    return rows, {"schemaOk": True, "rawRows": len(lines)}


def parse_dce_payload(items: List[dict], day: str, log: Logger) -> Tuple[List[dict], dict]:
    rows: List[dict] = []
    seen = set()
    for r in items:
        cid = str(r.get("contractId") or "").strip()
        if not cid:
            continue
        pc = _parse_contract(cid, "DCE", day)
        if not pc:
            continue
        sym, exp, cp, strike, contract = pc
        if sym not in ALLOWED.get("DCE", set()):
            continue
        if contract in seen:
            continue
        seen.add(contract)
        rows.append(_make_row(
            "DCE", sym, exp, cp, strike, contract, day,
            _f(r.get("close")), _f(r.get("clearPrice")), _f(r.get("lastClear")),
            _i(r.get("openInterest")), _i(r.get("volumn")), _i(r.get("diffI")),
            _f(r.get("delta")), f"{sym}{exp}", "dce_option_api",
        ))
    return rows, {"schemaOk": True, "rawRows": len(items)}


def parse_gfex_payload(obj: dict, day: str, log: Logger) -> Tuple[List[dict], dict]:
    if str(obj.get("code")) != "0":
        raise FetchError(f"GFEX 业务错误 code={obj.get('code')} msg={obj.get('msg')}", kind="http")
    items = obj.get("data")
    if not isinstance(items, list):
        raise FetchError("GFEX 缺少 data 列表", kind="schema")
    rows: List[dict] = []
    seen = set()
    for r in items:
        cid = str(r.get("delivMonth") or "").strip()
        if not cid:
            continue
        pc = _parse_contract(cid, "GFEX", day)
        if not pc:
            continue
        sym, exp, cp, strike, contract = pc
        if sym not in ALLOWED.get("GFEX", set()):
            continue
        if contract in seen:
            continue
        seen.add(contract)
        rows.append(_make_row(
            "GFEX", sym, exp, cp, strike, contract, day,
            _f(r.get("close")), _f(r.get("clearPrice")), _f(r.get("lastClear")),
            _i(r.get("openInterest")), _i(r.get("volumn")), _i(r.get("diffI")),
            _f(r.get("delta")), f"{sym}{exp}", "gfex_option_api",
        ))
    return rows, {"schemaOk": True, "rawRows": len(items)}


# ---------------------------------------------------------------------------
# 抓取入口
# ---------------------------------------------------------------------------

def fetch_exchange(day: str, exchange: str, session: requests.Session, log: Logger, dce_client=None):
    if exchange in ("SHFE", "INE"):
        url = (SHFE_URL if exchange == "SHFE" else INE_URL).format(day=day)
        obj = _retry(lambda: _http_get_json(session, url), f"{exchange} {day}", log)
        rows, meta = parse_shfe_payload(obj, day, log)
        if exchange == "INE":
            rows = [r for r in rows if r["exchange"] == "INE"]
        else:
            rows = [r for r in rows if r["exchange"] == "SHFE"]
        return rows, {**meta, "source": f"{exchange.lower()}_option_kx"}

    if exchange == "CZCE":
        url = CZCE_URL.format(year=day[:4], day=day)
        raw = _retry(lambda: _http_get_bytes(session, url), f"CZCE {day}", log)
        rows, meta = parse_czce_text(raw, day, log)
        return rows, {**meta, "source": "czce_option_txt"}

    if exchange == "DCE":
        if dce_client is None:
            raise FetchError("DCE 客户端未初始化（缺少 dce_config.json）", kind="auth")
        items = _retry(lambda: dce_client.get_option_day_quotes("all", day), f"DCE {day}", log)
        rows, meta = parse_dce_payload(items, day, log)
        return rows, {**meta, "source": "dce_option_api"}

    if exchange == "GFEX":
        headers = {"Referer": "http://www.gfex.com.cn/gfex/rihq/hqsj_tjsj.shtml"}

        def _post():
            resp = session.post(
                GFEX_URL, data={"trade_date": day, "trade_type": "1"},
                headers=headers, timeout=HTTP_TIMEOUT,
            )
            if resp.status_code == 404:
                raise EmptyData(day)
            if resp.status_code != 200:
                raise FetchError(f"HTTP {resp.status_code} GFEX {day}", kind="http")
            try:
                return resp.json()
            except Exception as exc:
                raise FetchError(f"GFEX JSON 解析失败: {exc}", kind="parse") from exc

        obj = _retry(_post, f"GFEX {day}", log)
        rows, meta = parse_gfex_payload(obj, day, log)
        return rows, {**meta, "source": "gfex_option_api"}

    raise FetchError(f"未知交易所 {exchange}", kind="schema")


# ---------------------------------------------------------------------------
# 落盘与检查点
# ---------------------------------------------------------------------------

def _gz_bytes(rows: List[dict]) -> bytes:
    text = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    return gzip.compress(text.encode("utf-8"), compresslevel=6, mtime=0)


class Checkpoint:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self.data: Dict[str, Any] = {"updatedAt": "", "days": {}}
        if path.exists():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(self.data.get("days"), dict):
                    self.data["days"] = {}
            except Exception:
                self.data = {"updatedAt": "", "days": {}}

    def status(self, day: str, exchange: str) -> str:
        with self._lock:
            return str(((self.data["days"].get(day) or {}).get(exchange) or {}).get("status") or "")

    def mark(self, day: str, exchange: str, status: str, rows: int = 0, size: int = 0,
             source: str = "", error: str = "", save: bool = True) -> None:
        with self._lock:
            self.data["days"].setdefault(day, {})[exchange] = {
                "status": status,
                "rows": int(rows),
                "bytes": int(size),
                "source": source,
                "error": error,
                "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            self.data["updatedAt"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if save:
                safe_io.atomic_save_json(self.path, self.data)

    def save(self) -> None:
        with self._lock:
            safe_io.atomic_save_json(self.path, self.data)

    def day_status(self, day: str) -> Dict[str, dict]:
        with self._lock:
            return dict(self.data["days"].get(day) or {})


def save_day(day: str, results: Dict[str, dict], log: Logger) -> dict:
    day_dir = DATA_DIR / day
    manifest = {
        "trade_date": day,
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "exchanges": results,
        "totalRows": sum(int(v.get("rows") or 0) for v in results.values()),
    }
    safe_io.atomic_save_json(day_dir / "_manifest.json", manifest)
    return manifest


def _day_file(day: str, exchange: str) -> Path:
    return DATA_DIR / day / f"{exchange}.json.gz"


def _existing_ok(day: str, exchange: str) -> bool:
    p = _day_file(day, exchange)
    return p.exists() and p.stat().st_size > 20


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def _parse_day(text: str) -> date:
    t = str(text or "").strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"非法日期: {text!r}（期望 YYYY-MM-DD 或 YYYYMMDD）")


def run(
    days: Sequence[date],
    exchanges: Sequence[str],
    *,
    force: bool = False,
    retry_failed: bool = False,
    retry_empty: bool = False,
    max_days: int = 0,
    log: Optional[Logger] = None,
) -> dict:
    log = log or Logger(LOG_PATH)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ckpt = Checkpoint(CHECKPOINT_PATH)

    dce_client = None
    if "DCE" in exchanges:
        try:
            import dce_api
            cfg = dce_api.DceConfig.load()
            dce_client = dce_api.DceApiClient(cfg, log=lambda m: log.log(m, "DCE"))
        except Exception as exc:  # noqa: BLE001
            log.log(f"DCE 客户端初始化失败，将跳过 DCE: {exc!r}", "ERROR")

    session = _session()
    stats = {"days": 0, "exchanges": 0, "rows": 0, "skipped": 0, "empty": 0, "failed": 0, "elapsedSec": 0}
    started = time.time()
    todo = list(days)
    if max_days and max_days > 0:
        todo = todo[:max_days]

    for d in todo:
        day = d.strftime("%Y%m%d")
        day_results: Dict[str, dict] = {}
        tasks: List[str] = []

        for exch in exchanges:
            if exch == "DCE" and dce_client is None:
                day_results[exch] = {"status": "failed", "rows": 0, "error": "DCE 客户端未初始化"}
                continue
            prev = ckpt.status(day, exch)
            if not force and _existing_ok(day, exch):
                if prev == "completed" or not retry_failed and not retry_empty:
                    day_results[exch] = {
                        "status": "completed" if prev == "completed" else "cached",
                        "rows": (ckpt.day_status(day).get(exch) or {}).get("rows", 0),
                        "bytes": _day_file(day, exch).stat().st_size,
                        "source": "existing_file",
                    }
                    stats["skipped"] += 1
                    continue
            if prev == "empty" and not retry_empty and not force:
                day_results[exch] = {"status": "empty", "rows": 0}
                stats["skipped"] += 1
                continue
            if prev == "failed" and not retry_failed and not force:
                # 失败日默认也重试（增量运行必须能自愈），仅当显式 --skip-failed 时才跳过
                pass
            tasks.append(exch)

        fetched: Dict[str, dict] = {}
        if tasks:
            with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
                futs = {
                    pool.submit(fetch_exchange, day, exch, session, log, dce_client): exch
                    for exch in tasks
                }
                for fut in as_completed(futs):
                    exch = futs[fut]
                    try:
                        rows, meta = fut.result()
                        if not rows:
                            raise EmptyData(day)
                        payload = _gz_bytes(rows)
                        if not safe_io.atomic_save_bytes(_day_file(day, exch), payload):
                            raise FetchError("文件原子写入失败", kind="io")
                        fetched[exch] = {
                            "status": "completed",
                            "rows": len(rows),
                            "bytes": len(payload),
                            "source": meta.get("source", ""),
                        }
                        stats["rows"] += len(rows)
                        stats["exchanges"] += 1
                    except EmptyData:
                        fetched[exch] = {"status": "empty", "rows": 0}
                        stats["empty"] += 1
                    except Exception as exc:  # noqa: BLE001
                        fetched[exch] = {"status": "failed", "rows": 0, "error": f"{type(exc).__name__}: {exc}"}
                        stats["failed"] += 1
                        log.log(f"{day} {exch} 失败: {type(exc).__name__}: {exc}", "ERROR")

        for exch in exchanges:
            if exch in day_results:
                continue
            info = fetched.get(exch) or {"status": "failed", "rows": 0, "error": "未执行"}
            day_results[exch] = info
            ckpt.mark(day, exch, info.get("status", "failed"),
                      rows=int(info.get("rows") or 0),
                      size=int(info.get("bytes") or 0),
                      source=str(info.get("source") or ""),
                      error=str(info.get("error") or ""),
                      save=False)
        ckpt.save()

        if any(v.get("status") == "completed" for v in day_results.values()) or force or retry_failed or retry_empty:
            manifest = save_day(day, day_results, log)
            stats["days"] += 1
            summary = " ".join(
                f"{exch}={day_results.get(exch, {}).get('rows', 0)}"
                for exch in exchanges
            )
            log.log(f"[下载] {day} {summary} | total={manifest['totalRows']} 行")

    stats["elapsedSec"] = round(time.time() - started, 1)
    return stats


def _default_end() -> date:
    """默认截止到最近一个已收盘交易日（当天 18:00 前回退到上一交易日）。"""
    now = datetime.now()
    today = now.date()
    if cal.is_trading_day(today) and now.hour >= 18:
        return today
    return cal.prev_trading_day(today)


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_stdout()
    parser = argparse.ArgumentParser(description="五所期权历史 EOD 下载器")
    parser.add_argument("--start", default="2024-12-02", help="起始日期 YYYY-MM-DD（默认 2024-12-02）")
    parser.add_argument("--end", default="", help="结束日期 YYYY-MM-DD（默认最近已收盘交易日）")
    parser.add_argument("--date", default="", help="单日 YYYY-MM-DD（覆盖 start/end）")
    parser.add_argument("--exchange", default="", help="逗号分隔：SHFE,INE,CZCE,DCE,GFEX")
    parser.add_argument("--force", action="store_true", help="已存在也重新下载")
    parser.add_argument("--retry-failed", action="store_true", help="仅重试失败/缺失的交易所-日")
    parser.add_argument("--retry-empty", action="store_true", help="重试 empty（交易所当日未发布）")
    parser.add_argument("--max-days", type=int, default=0, help="最多处理 N 个交易日（试跑用）")
    parser.add_argument("--json-out", default="", help="结果 JSON 输出路径")
    args = parser.parse_args(argv)

    exchanges = EXCHANGES
    if args.exchange:
        wanted = {x.strip().upper() for x in args.exchange.split(",") if x.strip()}
        exchanges = tuple(x for x in EXCHANGES if x in wanted)
        if not exchanges:
            print(f"[下载] 非法 --exchange: {args.exchange}")
            return 2

    try:
        if args.date:
            days = [_parse_day(args.date)]
        else:
            start = _parse_day(args.start)
            end = _parse_day(args.end) if args.end else _default_end()
            days = cal.list_trading_days(start, end)
    except ValueError as exc:
        print(f"[下载] {exc}")
        return 2

    if not days:
        print("[下载] 区间内没有交易日")
        return 0

    log = Logger(LOG_PATH)
    log.log("=" * 72)
    log.log(f"期权历史下载开始 · {days[0]} → {days[-1]} · {len(days)} 个交易日 · 交易所={','.join(exchanges)} "
            f"force={args.force}")
    log.log("=" * 72)

    stats = run(
        days, exchanges,
        force=args.force,
        retry_failed=args.retry_failed,
        retry_empty=args.retry_empty,
        max_days=args.max_days,
        log=log,
    )
    log.log(f"同步结束 · 完成 {stats['days']} 日 / 写入 {stats['exchanges']} 个文件 / {stats['rows']} 行 / "
            f"empty={stats['empty']} failed={stats['failed']} skipped={stats['skipped']} / "
            f"{stats['elapsedSec']}s")

    if args.json_out:
        out = {**stats, "start": days[0].isoformat(), "end": days[-1].isoformat(),
               "exchanges": list(exchanges)}
        safe_io.atomic_save_json(args.json_out, out)
        print(json.dumps(out, ensure_ascii=False, indent=2))

    return 0 if stats["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
