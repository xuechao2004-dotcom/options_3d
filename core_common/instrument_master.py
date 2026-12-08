# -*- coding: utf-8 -*-
"""品种主数据（Instrument Master）——全市场品种元数据的唯一入口。

职责：
1. 收敛交易所、合约乘数、保证金率、期权行权方式（BAW/B76）、上市日期等元数据。
2. 提供郑商所 3 位合约码 -> 4 位 YYMM 的动态换算（基于 trade_date，禁止硬编码前缀 "2"）。
3. 生成并读取 data/instrument_master.json；运行时只读 JSON，避免每次请求解析大文件。

数据来源与诚实性：
- 行权方式来自 options_bridge 的 RAW_SYMBOLS（DCE/CZCE/GFEX/INE SC 美式 -> BAW，
  SHFE/INE BC/NR/LU 欧式 -> B76），不得改动。
- 乘数优先使用 options_bridge / flow_bridge 已核对的静态值；未知品种写 null，
  并标注 multiplier_source="unknown"，不得臆造。
- 保证金率优先 contract_margin_rates.json 的 productRates.weighted/main，
  其次 margin_rates.json 的品种兜底值。
- listed_date 无法从官方元数据获得时，使用 hist 数据覆盖首日并标注
  listed_date_source="first_hist_trade_date"（表示数据覆盖起点，不是真实挂牌日）。
"""

from __future__ import annotations

import json
import os
import re
import sys
import calendar as _calendar
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from core_common import trading_calendar as _cal

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
MASTER_PATH = DATA_DIR / "instrument_master.json"
DTE_RULES_PATH = DATA_DIR / "futures_dte_rules.json"
TS_DIR = DATA_DIR / "ts"
HIST_DIR = TS_DIR / "hist"
SNAPSHOTS_JS = TS_DIR / "snapshots.js"
CONTRACT_MARGIN_PATH = BASE_DIR / "contract_margin_rates.json"
MARGIN_RATES_PATH = BASE_DIR / "margin_rates.json"

# ==================== 1. 63 个期权品种（与 options_bridge.RAW_SYMBOLS 对齐） ====================
# (代码, 名称, 交易所, 合约乘数, 行权方式)
OPTION_PRODUCTS: List[Tuple[str, str, str, Optional[float], str]] = [
    # 大商所 DCE (20) - 美式
    ("P", "棕榈油", "DCE", 10, "AMERICAN"),
    ("M", "豆粕", "DCE", 10, "AMERICAN"),
    ("Y", "豆油", "DCE", 10, "AMERICAN"),
    ("C", "玉米", "DCE", 10, "AMERICAN"),
    ("I", "铁矿石", "DCE", 100, "AMERICAN"),
    ("L", "塑料", "DCE", 5, "AMERICAN"),
    ("V", "PVC", "DCE", 5, "AMERICAN"),
    ("PP", "聚丙烯", "DCE", 5, "AMERICAN"),
    ("PG", "液化气", "DCE", 20, "AMERICAN"),
    ("EB", "苯乙烯", "DCE", 5, "AMERICAN"),
    ("EG", "乙二醇", "DCE", 10, "AMERICAN"),
    ("A", "豆一", "DCE", 10, "AMERICAN"),
    ("B", "豆二", "DCE", 10, "AMERICAN"),
    ("JD", "鸡蛋", "DCE", 10, "AMERICAN"),
    ("LH", "生猪", "DCE", 16, "AMERICAN"),
    ("JM", "焦煤", "DCE", 60, "AMERICAN"),
    ("J", "焦炭", "DCE", 100, "AMERICAN"),
    ("CS", "玉米淀粉", "DCE", 10, "AMERICAN"),
    ("LG", "原木", "DCE", 90, "AMERICAN"),
    ("BZ", "纯苯", "DCE", 30, "AMERICAN"),
    # 郑商所 CZCE (18) - 美式
    ("SR", "白糖", "CZCE", 10, "AMERICAN"),
    ("CF", "棉花", "CZCE", 5, "AMERICAN"),
    ("TA", "PTA", "CZCE", 5, "AMERICAN"),
    ("MA", "甲醇", "CZCE", 10, "AMERICAN"),
    ("RM", "菜粕", "CZCE", 10, "AMERICAN"),
    ("OI", "菜油", "CZCE", 10, "AMERICAN"),
    ("PF", "短纤", "CZCE", 5, "AMERICAN"),
    ("PK", "花生", "CZCE", 5, "AMERICAN"),
    ("PX", "对二甲苯", "CZCE", 5, "AMERICAN"),
    ("SH", "烧碱", "CZCE", 30, "AMERICAN"),
    ("SA", "纯碱", "CZCE", 20, "AMERICAN"),
    ("FG", "玻璃", "CZCE", 20, "AMERICAN"),
    ("UR", "尿素", "CZCE", 20, "AMERICAN"),
    ("AP", "苹果", "CZCE", 10, "AMERICAN"),
    ("SM", "锰硅", "CZCE", 5, "AMERICAN"),
    ("SF", "硅铁", "CZCE", 5, "AMERICAN"),
    ("PR", "瓶片", "CZCE", 15, "AMERICAN"),
    ("CJ", "红枣", "CZCE", 5, "AMERICAN"),
    # 上期所 SHFE (18) - 欧式
    ("CU", "沪铜", "SHFE", 5, "EUROPEAN"),
    ("AL", "沪铝", "SHFE", 5, "EUROPEAN"),
    ("ZN", "沪锌", "SHFE", 5, "EUROPEAN"),
    ("AU", "沪金", "SHFE", 1000, "EUROPEAN"),
    ("AG", "沪银", "SHFE", 15, "EUROPEAN"),
    ("RU", "天然橡胶", "SHFE", 10, "EUROPEAN"),
    ("RB", "螺纹钢", "SHFE", 10, "EUROPEAN"),
    ("BU", "沥青", "SHFE", 10, "EUROPEAN"),
    ("PB", "沪铅", "SHFE", 5, "EUROPEAN"),
    ("NI", "沪镍", "SHFE", 1, "EUROPEAN"),
    ("SN", "沪锡", "SHFE", 1, "EUROPEAN"),
    ("AO", "氧化铝", "SHFE", 20, "EUROPEAN"),
    ("BR", "合成橡胶", "SHFE", 5, "EUROPEAN"),
    ("FU", "燃料油", "SHFE", 10, "EUROPEAN"),
    ("HC", "热轧卷板", "SHFE", 10, "EUROPEAN"),
    ("SP", "纸浆", "SHFE", 10, "EUROPEAN"),
    ("SS", "不锈钢", "SHFE", 5, "EUROPEAN"),
    ("AD", "铸造铝合金", "SHFE", 10, "EUROPEAN"),
    # 能源中心 INE (4)：原油美式，其余欧式
    ("SC", "原油", "INE", 1000, "AMERICAN"),
    ("BC", "国际铜", "INE", 5, "EUROPEAN"),
    ("NR", "20号胶", "INE", 10, "EUROPEAN"),
    ("LU", "低硫燃油", "INE", 10, "EUROPEAN"),
    # 广期所 GFEX (3) - 美式
    ("SI", "工业硅", "GFEX", 5, "AMERICAN"),
    ("LC", "碳酸锂", "GFEX", 1, "AMERICAN"),
    ("PS", "多晶硅", "GFEX", 3, "AMERICAN"),
]

# ==================== 2. 仅期货、无期权的品种（hist 覆盖） ====================
EXTRA_PRODUCTS: List[Tuple[str, str, str, Optional[float], Optional[str]]] = [
    # (代码, 名称, 交易所, 乘数, 乘数来源)
    ("CY", "棉纱", "CZCE", 5, "static_known"),
    ("JR", "粳稻", "CZCE", 20, "static_known"),
    ("LR", "晚籼稻", "CZCE", 20, "static_known"),
    ("PM", "普麦", "CZCE", 50, "static_known"),
    ("RI", "早籼稻", "CZCE", 20, "static_known"),
    ("RS", "油菜籽", "CZCE", 10, "static_known"),
    ("WH", "强麦", "CZCE", 20, "static_known"),
    ("ZC", "动力煤", "CZCE", 100, "static_known"),
    ("RR", "粳米", "DCE", 10, "static_known"),
    ("PL", "丙烯", "CZCE", 5, "static_known"),
    ("PD", "钯", "GFEX", None, "unknown"),
    ("PT", "铂", "GFEX", None, "unknown"),
]

# ==================== 3. 8766 七板块映射（仅 63 资金流品种） ====================
FLOW_SECTORS: Dict[str, str] = {
    "AU": "贵金属", "AG": "贵金属",
    "CU": "有色金属", "AL": "有色金属", "ZN": "有色金属", "PB": "有色金属",
    "NI": "有色金属", "SN": "有色金属", "AO": "有色金属", "BC": "有色金属", "AD": "有色金属",
    "I": "黑色系", "RB": "黑色系", "HC": "黑色系", "JM": "黑色系", "J": "黑色系",
    "SS": "黑色系", "SM": "黑色系", "SF": "黑色系",
    "SC": "能源化工", "FU": "能源化工", "LU": "能源化工", "BU": "能源化工", "PG": "能源化工",
    "RU": "能源化工", "NR": "能源化工", "BR": "能源化工", "TA": "能源化工", "MA": "能源化工",
    "EG": "能源化工", "EB": "能源化工", "L": "能源化工", "V": "能源化工", "PP": "能源化工",
    "PF": "能源化工", "PX": "能源化工", "SH": "能源化工", "UR": "能源化工", "PR": "能源化工",
    "BZ": "能源化工", "SP": "能源化工",
    "P": "油脂油料", "Y": "油脂油料", "OI": "油脂油料", "M": "油脂油料", "RM": "油脂油料",
    "A": "油脂油料", "B": "油脂油料",
    "C": "农副软商", "CS": "农副软商", "SR": "农副软商", "CF": "农副软商", "JD": "农副软商",
    "LH": "农副软商", "AP": "农副软商", "CJ": "农副软商", "PK": "农副软商", "LG": "农副软商",
    "LC": "新能源/建材", "SI": "新能源/建材", "PS": "新能源/建材", "SA": "新能源/建材", "FG": "新能源/建材",
    # 仅期货品种
    "CY": "农副软商", "JR": "农副软商", "LR": "农副软商", "PM": "农副软商", "RI": "农副软商",
    "RS": "农副软商", "WH": "农副软商", "RR": "农副软商",
    "ZC": "能源化工", "PL": "能源化工",
    "PD": "有色金属", "PT": "有色金属",
}

# 板块英文短码（与 snapshots.js products.sector 对齐，供前端色板使用）
SECTOR_EN: Dict[str, str] = {
    "贵金属": "MT", "有色金属": "MT", "黑色系": "FE", "能源化工": "EN",
    "油脂油料": "OS", "农副软商": "AG", "新能源/建材": "BK",
}

CZCE_PRODUCTS = {row[0] for row in OPTION_PRODUCTS if row[2] == "CZCE"} | {
    row[0] for row in EXTRA_PRODUCTS if row[2] == "CZCE"
}

# 8766 资金流覆盖的 63 个品种（与期权品种集合一致，不含 PD/PT/PL/CY 等纯期货）
FLOW_PRODUCTS = frozenset(row[0] for row in OPTION_PRODUCTS)


_MONTH_DAYS_CACHE: Dict[Tuple[int, int], List[date]] = {}


def _month_trading_days(year: int, month: int) -> List[date]:
    key = (year, month)
    if key not in _MONTH_DAYS_CACHE:
        last = _calendar.monthrange(year, month)[1]
        _MONTH_DAYS_CACHE[key] = _cal.list_trading_days(
            date(year, month, 1), date(year, month, last)
        )
    return _MONTH_DAYS_CACHE[key]


def compute_rule_expiry(rule: Optional[dict], exp: str, trade_date) -> Optional[date]:
    """按规则计算期货到期日；rule 为空或类型未知返回 None。"""
    if not rule or len(str(exp)) != 4:
        return None
    try:
        year = 2000 + int(exp[:2])
        month = int(exp[2:])
    except (ValueError, IndexError):
        return None
    typ = rule.get("type")
    if typ == "by_year":
        sub = (rule.get("years") or {}).get(str(exp)[:2]) or rule.get("default")
        return compute_rule_expiry(sub, exp, trade_date)
    if typ == "nth_trading_day":
        days = _month_trading_days(year, month)
        n = int(rule.get("n") or 0)
        return days[n - 1] if 0 < n <= len(days) else None
    if typ == "calendar_day":
        day = int(rule.get("day") or 0)
        last = _calendar.monthrange(year, month)[1]
        day = max(1, min(last, day))
        d = date(year, month, day)
        for _ in range(15):
            if _cal.is_trading_day(d):
                return d
            d += timedelta(days=1)
        return d
    if typ == "prev_month_last_trading_day":
        py, pm = (year - 1, 12) if month == 1 else (year, month - 1)
        days = _month_trading_days(py, pm)
        return days[-1] if days else None
    if typ == "month_last_trading_day":
        days = _month_trading_days(year, month)
        return days[-1] if days else None
    return None


def futures_rule_expiry(sym: str, exp: str, trade_date) -> Optional[date]:
    """按品种主数据中的 futuresDteRule 计算到期日。"""
    rule = (get_product(sym) or {}).get("futuresDteRule")
    return compute_rule_expiry(rule, exp, trade_date)


def futures_expiry_for(sym: str, exp: str) -> Optional[str]:
    """返回历史反推的明确到期日（YYYY-MM-DD），没有则返回 None。"""
    item = get_product(sym) or {}
    mapping = item.get("futuresExpiryMap") or {}
    entry = mapping.get(str(exp))
    if isinstance(entry, dict):
        value = entry.get("expiry")
        return str(value) if value else None
    if isinstance(entry, str):
        return entry
    return None


# ==================== 4. 郑商所 3 位码动态换算 ====================
def _coerce_trade_date(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"无法解析 trade_date: {value!r}")


def normalize_czce_code(code, trade_date) -> str:
    """郑商所 3 位合约码 -> 4 位 YYMM。

    规则（禁止硬编码 "2" 前缀）：
      - 4 位码原样返回；
      - 3 位码的首位是年份个位，后两位是月份；
      - 以 trade_date 为锚点，在 trade_date 前后 13~30 个月的候选年份中，
        选择距离 trade_date 最近的合理解释。
    例：trade_date=2025-12-04，AP612 -> 2612；AP701 -> 2701。
    """
    s = re.sub(r"\D", "", str(code or ""))
    if len(s) == 4:
        return s
    if len(s) != 3:
        return s

    td = _coerce_trade_date(trade_date)
    year_digit = int(s[0])
    month = int(s[1:])
    if not (1 <= month <= 12):
        return ""

    decade = (td.year // 10) * 10
    candidates = [decade + year_digit - 10, decade + year_digit, decade + year_digit + 10]
    trade_ym = td.year * 12 + (td.month - 1)
    best_ym: Optional[int] = None
    for year in candidates:
        ym = year * 12 + (month - 1)
        delta = ym - trade_ym
        # 已到期 13 个月以内仍可能出现在历史文件中；未来最多 30 个月
        if -13 <= delta <= 30:
            if best_ym is None or abs(delta) < abs(best_ym - trade_ym):
                best_ym = ym
    if best_ym is None:
        best_ym = (decade + year_digit) * 12 + (month - 1)

    year = best_ym // 12
    mon = best_ym % 12 + 1
    return f"{year % 100:02d}{mon:02d}"


def infer_contract_exp(contract, trade_date, exchange: str = "") -> str:
    """从完整合约代码推断 4 位 YYMM；郑商所走动态规则，其余取末尾 3~4 位。"""
    raw = str(contract or "").strip().upper()
    m = re.search(r"([A-Z]*)(\d{3,4})$", raw)
    if not m:
        return ""
    digits = m.group(2)
    if exchange.upper() == "CZCE" or len(digits) == 3:
        return normalize_czce_code(digits, trade_date)
    return digits


# ==================== 5. 构建 / 读取主数据 ====================
def _safe_float(value) -> Optional[float]:
    try:
        f = float(value)
        return f if f == f and abs(f) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _read_json(path: Path) -> Optional[dict]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _first_hist_date(sym: str) -> Optional[str]:
    """只读 hist 文件开头，取 dates[0]，避免解析 40MB+ 全量 JSON。"""
    path = HIST_DIR / f"{sym.upper()}.js"
    if not path.is_file():
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            head = f.read(65536)
        m = re.search(r'"dates"\s*:\s*\[\s*"(\d{4}-\d{2}-\d{2})"', head)
        return m.group(1) if m else None
    except OSError:
        return None


def _load_snapshot_products() -> Dict[str, dict]:
    """从旧 snapshots.js 读取 products（名称/交易所/板块），仅作为补齐信息。"""
    if not SNAPSHOTS_JS.is_file():
        return {}
    try:
        with open(SNAPSHOTS_JS, "r", encoding="utf-8") as f:
            head = f.read(2_000_000)
        i = head.find('"products"')
        if i < 0:
            return {}
        j = head.find('"snapshots"', i)
        if j < 0:
            j = head.find('},"meta"', i)
        chunk = head[i:j]
        obj_start = chunk.find("{")
        depth = 0
        end = -1
        for k, ch in enumerate(chunk[obj_start:], start=obj_start):
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = k
                    break
        if end < 0:
            return {}
        products = json.loads(chunk[obj_start:end + 1])
        return products if isinstance(products, dict) else {}
    except (OSError, ValueError):
        return {}


def _load_margin_rates() -> Tuple[Dict[str, float], Dict[str, float]]:
    """返回 (product_weighted, floor_rates)。"""
    weighted: Dict[str, float] = {}
    floor: Dict[str, float] = {}
    contract = _read_json(CONTRACT_MARGIN_PATH) or {}
    for sym, item in (contract.get("productRates") or {}).items():
        if not isinstance(item, dict):
            continue
        rate = _safe_float(item.get("weighted"))
        if rate is None:
            rate = _safe_float(item.get("main"))
        if rate is None:
            rate = _safe_float(item.get("min"))
        if rate is not None and 0 < rate < 1:
            weighted[str(sym).upper()] = rate
    floor_data = _read_json(MARGIN_RATES_PATH) or {}
    for sym, rate in (floor_data.get("rates") or {}).items():
        val = _safe_float(rate)
        if val is not None and 0 < val < 1:
            floor[str(sym).upper()] = val
    return weighted, floor


def build_master(write: bool = True) -> dict:
    """构建主数据并原子写入 data/instrument_master.json。"""
    snap_products = _load_snapshot_products()
    weighted, floor = _load_margin_rates()
    products: Dict[str, dict] = {}

    def _put(sym: str, name: str, exchange: str, mult: Optional[float],
             style_code: Optional[str], mult_source: str) -> None:
        sym = sym.upper()
        if sym in products:
            return
        snap = snap_products.get(sym) or {}
        ex = (snap.get("exchange") or exchange or "").upper()
        sector_cn = FLOW_SECTORS.get(sym)
        margin = weighted.get(sym)
        margin_source = "contract_margin_rates.weighted"
        if margin is None:
            margin = floor.get(sym)
            margin_source = "margin_rates.floor" if margin is not None else "unavailable"
        first_date = _first_hist_date(sym)
        style = None
        if style_code == "AMERICAN":
            style = "BAW"
        elif style_code == "EUROPEAN":
            style = "B76"
        products[sym] = {
            "symbol": sym,
            "name": snap.get("name") or name,
            "exchange": ex,
            "sector": sector_cn,
            "sectorEn": snap.get("sector") or SECTOR_EN.get(sector_cn or "", None),
            "multiplier": mult,
            "multiplierSource": mult_source,
            "marginRate": round(margin, 6) if margin is not None else None,
            "marginRateSource": margin_source,
            "optionStyleCode": style_code,
            "optionStyle": style,
            "isOptionProduct": style is not None,
            "listedDate": first_date,
            "listedDateSource": "first_hist_trade_date" if first_date else "unknown",
            "czceCodeRule": (
                {
                    "type": "czce_3digit_dynamic_year",
                    "anchor": "trade_date",
                    "note": "3 位码首位为年份个位，按 trade_date 在前后 13~30 个月窗口内动态推算，禁止硬编码 2 前缀",
                }
                if ex == "CZCE"
                else None
            ),
        }

    for sym, name, ex, mult, style in OPTION_PRODUCTS:
        _put(sym, name, ex, mult, style, "options_bridge.raw_symbols")
    for sym, name, ex, mult, source in EXTRA_PRODUCTS:
        _put(sym, name, ex, mult, None, source or "unknown")

    # snapshots.js 中可能还有额外品种（例如旧版本扩展），宽容纳入
    for sym, item in snap_products.items():
        sym_u = str(sym).upper()
        if sym_u in products or not isinstance(item, dict):
            continue
        ex = str(item.get("exchange") or "").upper()
        products[sym_u] = {
            "symbol": sym_u,
            "name": item.get("name") or sym_u,
            "exchange": ex,
            "sector": FLOW_SECTORS.get(sym_u),
            "sectorEn": item.get("sector"),
            "multiplier": None,
            "multiplierSource": "unknown",
            "marginRate": weighted.get(sym_u) or floor.get(sym_u),
            "marginRateSource": (
                "contract_margin_rates.weighted" if sym_u in weighted
                else ("margin_rates.floor" if sym_u in floor else "unavailable")
            ),
            "optionStyleCode": None,
            "optionStyle": None,
            "isOptionProduct": False,
            "listedDate": _first_hist_date(sym_u),
            "listedDateSource": "first_hist_trade_date" if _first_hist_date(sym_u) else "unknown",
            "czceCodeRule": None,
        }

    # 合并历史反推的期货到期日规则（若已生成）
    dte_rules = _read_json(DTE_RULES_PATH) or {}
    for sym, rule in (dte_rules.get("rules") or {}).items():
        sym_u = str(sym).upper()
        if sym_u in products:
            products[sym_u]["futuresDteRule"] = rule

    payload = {
        "schemaVersion": 1,
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": {
            "optionMeta": "options_bridge.RAW_SYMBOLS",
            "multiplier": "options_bridge.RAW_SYMBOLS + flow_bridge.RAW_FUTURES + static_known",
            "margin": "contract_margin_rates.json / margin_rates.json",
            "listedDate": "data/ts/hist/*.js 首个交易日（覆盖起点，非真实挂牌日）",
            "czceCodeRule": "基于 trade_date 的 3 位码动态换算",
        },
        "count": len(products),
        "products": dict(sorted(products.items())),
    }

    if write:
        _atomic_save_json(MASTER_PATH, payload)
    _MASTER_CACHE.clear()
    _MASTER_CACHE.update(payload)
    return payload


def _atomic_save_json(path: Path, payload: dict) -> bool:
    """优先复用 maintenance/safe_io.atomic_save_json；失败时回退临时文件替换。"""
    maint = str(BASE_DIR / "maintenance")
    if maint not in sys.path:
        sys.path.insert(0, maint)
    try:
        from safe_io import atomic_save_json  # type: ignore

        if atomic_save_json(path, payload):
            return True
    except Exception:
        pass
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return True
    except Exception:
        return False


_MASTER_CACHE: Dict[str, dict] = {}


def load_master(force: bool = False) -> dict:
    """读取主数据；文件缺失时自动构建并写入。"""
    if _MASTER_CACHE and not force:
        return _MASTER_CACHE
    data = _read_json(MASTER_PATH)
    if not data or not data.get("products"):
        return build_master(write=True)
    _MASTER_CACHE.clear()
    _MASTER_CACHE.update(data)
    return data


def get_product(sym: str) -> Optional[dict]:
    return (load_master().get("products") or {}).get(str(sym or "").upper())


def all_products() -> Dict[str, dict]:
    return load_master().get("products") or {}


def exchange_of(sym: str) -> str:
    item = get_product(sym)
    return str((item or {}).get("exchange") or "").upper()


def multiplier_of(sym: str) -> Optional[float]:
    return _safe_float((get_product(sym) or {}).get("multiplier"))


def margin_rate_of(sym: str) -> Optional[float]:
    return _safe_float((get_product(sym) or {}).get("marginRate"))


def option_style_of(sym: str) -> Optional[str]:
    return (get_product(sym) or {}).get("optionStyle")


def sector_of(sym: str) -> Optional[str]:
    return (get_product(sym) or {}).get("sector")


if __name__ == "__main__":
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    master = build_master(write=True)
    print(f"[InstrumentMaster] 已生成 {MASTER_PATH}")
    print(f"[InstrumentMaster] 品种数={master['count']}")
    for sym in ("P", "SR", "CU", "SC", "SI", "ZC"):
        print(f"  {sym}: {json.dumps(master['products'].get(sym), ensure_ascii=False)}")
