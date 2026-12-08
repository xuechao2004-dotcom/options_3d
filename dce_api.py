# -*- coding: utf-8 -*-
"""
大商所（DCE）官方 API v1.0 客户端
==================================

官方入口：
  POST /dceapi/cms/auth/accessToken        apikey 头 + secret 换 token
  GET  /dceapi/forward/publicweb/maxTradeDate
  GET  /dceapi/forward/publicweb/variety
  POST /dceapi/forward/publicweb/dailystat/dayQuotes       日行情（收盘后）
  POST /dceapi/forward/publicweb/dailystat/tiNightQuotes   夜盘行情
  POST /dceapi/forward/publicweb/dailystat/wbillWeeklyQuotes 仓单日报

凭证只从本机 dce_config.json 或环境变量读取，不写入前端、不硬编码：
  DCE_API_KEY / DCE_SECRET / DCE_API_BASE
  dce_config.json: {"api_key": "...", "secret": "...", "base_url": "...", "enabled": true}

本模块只负责“可靠取数 + 标准化”，不做任何期限结构计算。
"""
from __future__ import annotations

import json
import os
import random
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG_PATH = os.path.join(BASE_DIR, "dce_config.json")
DEFAULT_BASE_URL = "http://www.dce.com.cn"

AUTH_PATH = "/dceapi/cms/auth/accessToken"
PATH_MAX_TRADE_DATE = "/dceapi/forward/publicweb/maxTradeDate"
PATH_VARIETY = "/dceapi/forward/publicweb/variety"
PATH_DAY_QUOTES = "/dceapi/forward/publicweb/dailystat/dayQuotes"
PATH_NIGHT_QUOTES = "/dceapi/forward/publicweb/dailystat/tiNightQuotes"
PATH_WBILL = "/dceapi/forward/publicweb/dailystat/wbillWeeklyQuotes"

TOKEN_DEFAULT_TTL = 3600
TOKEN_EXPIRY_BUFFER = 60


class DceApiError(Exception):
    """大商所 API 业务/协议错误。"""


class DceAuthError(DceApiError):
    """鉴权失败。"""


class DceRateLimitError(DceApiError):
    """触发限流。"""

    def __init__(self, message: str, retry_after: float = 2.0):
        self.retry_after = retry_after
        super().__init__(message)


class _TokenExpired(Exception):
    """内部信号：token 过期，需要刷新后重试。"""


def _safe_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(str(value).strip().replace(",", ""))
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def _safe_int(value: Any, default: int = 0) -> int:
    f = _safe_float(value)
    return int(f) if f is not None else default


@dataclass
class DceConfig:
    api_key: str
    secret: str
    base_url: str = DEFAULT_BASE_URL
    timeout: float = 20.0
    enabled: bool = True
    min_interval: float = 1.5
    source: str = "file"

    @classmethod
    def load(cls, path: Optional[str] = None) -> Optional["DceConfig"]:
        """环境变量优先，其次本机 dce_config.json；缺失凭证返回 None。"""
        path = path or DEFAULT_CONFIG_PATH
        data: Dict[str, Any] = {}
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, json.JSONDecodeError):
                data = {}

        api_key = str(os.getenv("DCE_API_KEY") or data.get("api_key") or "").strip()
        secret = str(os.getenv("DCE_SECRET") or data.get("secret") or "").strip()
        if not api_key or not secret:
            return None
        enabled = data.get("enabled", True)
        if isinstance(enabled, str):
            enabled = enabled.strip().lower() not in ("0", "false", "no", "off")
        return cls(
            api_key=api_key,
            secret=secret,
            base_url=str(os.getenv("DCE_API_BASE") or data.get("base_url") or DEFAULT_BASE_URL).rstrip("/"),
            timeout=float(data.get("timeout") or 20.0),
            enabled=bool(enabled),
            min_interval=float(data.get("min_interval") or 1.5),
            source="env" if (os.getenv("DCE_API_KEY") or os.getenv("DCE_SECRET")) else "file",
        )

    def masked_key(self) -> str:
        key = self.api_key or ""
        return key[:4] + "***" + key[-2:] if len(key) > 7 else "***"


class DceApiClient:
    """线程安全的大商所官方 API 客户端。"""

    def __init__(self, config: DceConfig, log: Callable[[str], None] = print):
        self.config = config
        self.log = log
        self.session = requests.Session()
        # 与项目其它行情源一致：绕开系统代理，避免本机代理干扰直连
        self.session.trust_env = False
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) dce-api/1.0",
            "Accept": "application/json",
        })
        self._lock = threading.RLock()
        self._token: Optional[str] = None
        self._expires_at: float = 0.0
        # 官方接口限流较敏感：串行请求 + 最小间隔，避免批量刷新触发 501
        self._min_interval = max(0.5, float(config.min_interval or 1.5))
        self._last_request_ts = 0.0
        self._quote_cache: Dict[Tuple[str, str, str], Dict[str, dict]] = {}
        self._max_td_cache: Tuple[float, Optional[str]] = (0.0, None)

    def _throttle(self) -> None:
        """串行化并限制最小请求间隔（持有锁期间等待，防止多线程并发打爆接口）。"""
        wait = self._min_interval - (time.time() - self._last_request_ts)
        if wait > 0:
            time.sleep(wait)
        self._last_request_ts = time.time()

    # ---------- 鉴权 ----------
    def _token_valid(self) -> bool:
        return bool(self._token) and time.time() < (self._expires_at - TOKEN_EXPIRY_BUFFER)

    def _authenticate(self, force: bool = False) -> str:
        with self._lock:
            if not force and self._token_valid():
                return self._token or ""
            url = self.config.base_url + AUTH_PATH
            headers = {
                "Content-Type": "application/json",
                "apikey": self.config.api_key,
            }
            payload = {"secret": self.config.secret}

            def _do() -> dict:
                with self._lock:
                    self._throttle()
                    resp = self.session.post(url, json=payload, headers=headers, timeout=self.config.timeout)
                resp.raise_for_status()
                try:
                    return resp.json()
                except ValueError as exc:
                    raise DceAuthError(f"鉴权响应非 JSON: {exc}") from exc

            data = self._retry(_do, "dce.auth")
            code = int(data.get("code") or 0)
            body = data.get("data") if isinstance(data.get("data"), dict) else {}
            token = body.get("token") or data.get("token")
            if code != 200 or not token:
                msg = data.get("message") or data.get("msg") or "unknown"
                raise DceAuthError(f"大商所鉴权失败 code={code}: {msg}")
            expires_in = _safe_int(body.get("expiresIn") or data.get("expiresIn"), TOKEN_DEFAULT_TTL)
            self._token = str(token)
            self._expires_at = time.time() + max(60, expires_in)
            self.log(f"[dce] 鉴权成功 key={self.config.masked_key()} ttl={expires_in}s")
            return self._token

    # ---------- HTTP ----------
    @staticmethod
    def _is_retryable(exc: Exception) -> bool:
        return isinstance(exc, (requests.RequestException, DceRateLimitError))

    def _retry(self, fn: Callable[[], Any], label: str, attempts: int = 3) -> Any:
        last: Optional[Exception] = None
        for attempt in range(1, attempts + 1):
            try:
                return fn()
            except Exception as exc:  # noqa: BLE001
                last = exc
                if not self._is_retryable(exc) or attempt >= attempts:
                    raise
                if isinstance(exc, DceRateLimitError):
                    delay = min(20.0, max(exc.retry_after, 4.0 * attempt))
                else:
                    delay = min(6.0, 0.8 * (2 ** (attempt - 1))) + random.uniform(0, 0.3)
                self.log(f"[dce] {label} 第 {attempt}/{attempts} 次失败: {exc!r}；{delay:.2f}s 后重试")
                time.sleep(delay)
        raise DceApiError(f"{label} 重试失败: {last!r}")

    def _request(
        self,
        method: str,
        path: str,
        body: Optional[dict] = None,
        *,
        trade_type: int = 1,
        lang: str = "zh",
        allow_auth_retry: bool = True,
    ) -> Any:
        token = self._authenticate()
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "apikey": self.config.api_key,
            "tradeType": str(trade_type),
            "lang": lang,
        }
        url = self.config.base_url + path

        def _do() -> Any:
            with self._lock:
                self._throttle()
                resp = self.session.request(
                    method=method,
                    url=url,
                    json=body,
                    headers=headers,
                    timeout=self.config.timeout,
                )
            resp.raise_for_status()
            try:
                data = resp.json()
            except ValueError as exc:
                raise DceApiError(f"{path} 响应非 JSON: {exc}") from exc
            code = int(data.get("code") if data.get("code") is not None else 200)
            if code in (401, 402, 403):
                raise _TokenExpired()
            if code == 501:
                retry_after = 5.0
                try:
                    retry_after = float(resp.headers.get("Retry-After") or retry_after)
                except (TypeError, ValueError):
                    pass
                raise DceRateLimitError(f"{path} 触发限流", retry_after=retry_after)
            if code != 200:
                msg = data.get("message") or data.get("msg") or "unknown"
                raise DceApiError(f"{path} 业务错误 code={code}: {msg}")
            return data.get("data")

        try:
            return self._retry(_do, path)
        except _TokenExpired:
            if not allow_auth_retry:
                raise DceAuthError(f"{path} token 失效且已重试过")
            self._authenticate(force=True)
            return self._request(
                method, path, body,
                trade_type=trade_type, lang=lang, allow_auth_retry=False,
            )

    # ---------- 通用 ----------
    def get_max_trade_date(self) -> Optional[str]:
        """返回当前归属交易日 YYYYMMDD（60 秒内存缓存，批量构建只取一次）。"""
        with self._lock:
            ts, cached = self._max_td_cache
        if cached and (time.time() - ts) < 60:
            return cached
        data = self._request("GET", PATH_MAX_TRADE_DATE)
        value = None
        if isinstance(data, dict) and data.get("tradeDate"):
            value = str(data["tradeDate"])
        with self._lock:
            self._max_td_cache = (time.time(), value)
        return value

    def get_variety_list(self, trade_type: int = 1) -> List[dict]:
        data = self._request("GET", PATH_VARIETY, trade_type=trade_type)
        return [x for x in (data or []) if isinstance(x, dict)]

    # ---------- 行情 ----------
    def get_day_quotes(self, variety_id: str, trade_date: str) -> Dict[str, dict]:
        """日行情（收盘后官方结算数据）。trade_date 格式 YYYYMMDD。"""
        self._validate_date(trade_date)
        cache_key = ("eod", variety_id.lower(), trade_date)
        with self._lock:
            cached = self._quote_cache.get(cache_key)
        if cached is not None:
            return cached
        data = self._request(
            "POST", PATH_DAY_QUOTES,
            {"tradeDate": trade_date, "tradeType": "1", "varietyId": variety_id.lower()},
        )
        result = self._normalize_quotes(data, session="eod")
        with self._lock:
            self._quote_cache[cache_key] = result
        return result

    def get_option_day_quotes(self, variety_id: str, trade_date: str) -> List[dict]:
        """期权日行情（tradeType=2），返回交易所原始列表（未做字段标准化）。

        仅用于历史期权归档；不改动期货日行情 get_day_quotes 的既有口径。
        """
        self._validate_date(trade_date)
        cache_key = ("opt_eod", variety_id.lower(), trade_date)
        with self._lock:
            cached = self._quote_cache.get(cache_key)
        if cached is not None:
            return cached
        data = self._request(
            "POST", PATH_DAY_QUOTES,
            {"tradeDate": trade_date, "tradeType": "2", "varietyId": variety_id.lower()},
            trade_type=2,
        )
        result = data if isinstance(data, list) else []
        with self._lock:
            self._quote_cache[cache_key] = result
        return result

    def get_night_quotes(self, variety: str, trade_date: str) -> Dict[str, dict]:
        """夜盘行情（归属交易日 trade_date 的夜盘）。"""
        self._validate_date(trade_date)
        cache_key = ("night", variety.lower(), trade_date)
        with self._lock:
            cached = self._quote_cache.get(cache_key)
        if cached is not None:
            return cached
        data = self._request(
            "POST", PATH_NIGHT_QUOTES,
            {"tradeDate": trade_date, "tradeType": "1", "variety": variety.lower()},
        )
        result = self._normalize_quotes(data, session="night")
        with self._lock:
            self._quote_cache[cache_key] = result
        return result

    @staticmethod
    def _validate_date(value: str) -> None:
        if not re.fullmatch(r"\d{8}", str(value or "")):
            raise DceApiError(f"非法交易日: {value!r}，应为 YYYYMMDD")

    @staticmethod
    def _normalize_quotes(data: Any, session: str) -> Dict[str, dict]:
        rows = data if isinstance(data, list) else []
        out: Dict[str, dict] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            raw_code = row.get("contractId") or row.get("delivMonth") or ""
            code = re.sub(r"\s+", "", str(raw_code)).upper()
            if not code or code == "总计":
                continue
            close = _safe_float(row.get("close"))
            last_price = _safe_float(row.get("lastPrice"))
            clear_price = _safe_float(row.get("clearPrice"))
            last_clear = _safe_float(row.get("lastClear"))
            price = last_price if session == "night" else close
            if not price or price <= 0:
                price = close if close and close > 0 else clear_price
            oi = _safe_int(row.get("openInterest"))
            volume = _safe_int(row.get("volumn", row.get("volume")))
            out[code] = {
                "code": code,
                "variety": row.get("variety"),
                "session": session,
                "price": price if price and price > 0 else None,
                "close": close if close and close > 0 else None,
                "settle": clear_price if clear_price and clear_price > 0 else None,
                "prev_settle": last_clear if last_clear and last_clear > 0 else None,
                "oi": max(0, oi),
                "volume": max(0, volume),
                "oi_chg": _safe_int(row.get("diffI")) if row.get("diffI") is not None else None,
                "turnover": _safe_float(row.get("turnover")),
                "source": "dce_api_night" if session == "night" else "dce_api_eod",
            }
        return out

    # ---------- 仓单 ----------
    def get_warehouse_receipts(self, variety_id: str, trade_date: str) -> dict:
        """大商所仓单日报原始结构（entityList 按仓库/品牌拆分）。"""
        self._validate_date(trade_date)
        data = self._request(
            "POST", PATH_WBILL,
            {"varietyId": variety_id.lower(), "tradeDate": trade_date},
        )
        return data if isinstance(data, dict) else {}

    def summarize_warehouse_receipts(self, variety_id: str, trade_date: str) -> dict:
        """汇总仓单日报：总量、增减、仓库明细，便于写入 receipt.jsonl。

        注意：官方 entityList 末尾会附带 1~2 行「合计」记录（whAbbr 为空），
        直接 sum 会重复计算；这里按仓库名拆分明细行与合计行，总量以明细行为准，
        并用合计行做一致性校验。
        """
        data = self.get_warehouse_receipts(variety_id, trade_date)
        entities = data.get("entityList") if isinstance(data.get("entityList"), list) else []
        details: List[dict] = []
        total_rows: List[dict] = []
        gen_dates: List[str] = []
        for item in entities:
            if not isinstance(item, dict):
                continue
            name = str(item.get("whAbbr") or item.get("deliveryAbbr") or "").strip()
            qty = _safe_int(item.get("wbillQty"))
            d = _safe_int(item.get("diff"))
            gen = str(item.get("genDate") or "").strip()
            if gen:
                gen_dates.append(gen)
            row = {
                "warehouse": name,
                "last_qty": _safe_int(item.get("lastWbillQty")),
                "qty": qty,
                "diff": d,
                "variety": item.get("variety"),
                "variety_id": item.get("varietyOrder"),
                "group_code": item.get("groupCodeOrder"),
                "wh_code": item.get("whCodeOrder"),
                "gen_date": gen,
            }
            if name:
                details.append(row)
            else:
                total_rows.append(row)

        # 官方明细存在“集团汇总行 + 仓库明细行”的层级：
        # 若某行的 whCodeOrder 是另一行的前缀（xxx 与 xxx_yyy），前者是汇总行，需剔除，
        # 否则玉米等品种会重复计算（如 C 12-07：明细重复后 123,863，真实 87,129）。
        codes = [str(r.get("wh_code") or "") for r in details]
        parent_codes = set()
        for a in codes:
            if not a:
                continue
            for b in codes:
                if b and b != a and b.startswith(a + "_"):
                    parent_codes.add(a)
                    break
        leaves = [r for r in details if str(r.get("wh_code") or "") not in parent_codes]

        leaf_total = sum(r["qty"] for r in leaves)
        leaf_diff = sum(r["diff"] for r in leaves)
        reported_total = total_rows[-1]["qty"] if total_rows else None
        reported_diff = total_rows[-1]["diff"] if total_rows else None
        # 总量以官方合计行为准；无合计行时退回叶子明细
        total = reported_total if reported_total is not None else leaf_total
        diff = reported_diff if reported_diff is not None else leaf_diff
        # 无任何 entityList 时代表当日仓单日报尚未发布，不能把请求日期当成数据日期
        available = bool(details or total_rows)
        report_date = max(gen_dates) if gen_dates else None
        return {
            "variety_id": variety_id.upper(),
            "trade_date": str(trade_date),
            "report_date": report_date,
            "available": available,
            "asof": f"{report_date[:4]}-{report_date[4:6]}-{report_date[6:]}"
            if report_date and len(report_date) == 8 else None,
            "total": total,
            "diff": diff,
            "leaf_total": leaf_total,
            "leaf_diff": leaf_diff,
            "reported_total": reported_total,
            "reported_diff": reported_diff,
            "total_consistent": (reported_total is None or reported_total == leaf_total),
            "warehouses": leaves,
            "total_rows": total_rows,
            "source": "dce_api",
            "if_agio_flag": data.get("ifAgioFlag"),
        }


def get_default_client(log: Callable[[str], None] = print) -> Optional[DceApiClient]:
    """按本机配置创建客户端；未配置凭证返回 None（不影响主流程）。"""
    config = DceConfig.load()
    if not config or not config.enabled:
        return None
    return DceApiClient(config, log=log)


if __name__ == "__main__":
    # 本机自检：python dce_api.py
    cfg = DceConfig.load()
    if not cfg:
        print("[dce] 未找到 dce_config.json 或 DCE_API_KEY/DCE_SECRET，跳过")
        raise SystemExit(1)
    cli = DceApiClient(cfg)
    td = cli.get_max_trade_date()
    print("[dce] maxTradeDate =", td)
    if td:
        for variety in ("p", "m"):
            night = cli.get_night_quotes(variety, td)
            day = cli.get_day_quotes(variety, td)
            print(f"[dce] {variety} night={len(night)} day={len(day)}")
            sample = next(iter(night.values()), None) or next(iter(day.values()), None)
            if sample:
                print("       sample:", json.dumps(sample, ensure_ascii=False))
