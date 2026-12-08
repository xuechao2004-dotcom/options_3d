# -*- coding: utf-8 -*-
"""统一中国商品期货交易日历（2025-2027）。

设计原则：
1. 只做日期归属与序列计算，不涉及任何行情口径。
2. 夜盘 21:00 之后归属下一个交易日；周六凌晨 02:30 前的夜盘属于周五夜盘，
   同样归属下一个交易日。
3. 非交易日（周末/法定节假日）默认回落到最近一个已结束的交易日，
   周末凌晨夜盘除外。

与 options_bridge.py 现有的 is_trading_day / prev_trading_day 保持同一份
CN_HOLIDAYS，避免两套日历漂移；本模块作为新代码的唯一入口。
"""

from __future__ import annotations

from datetime import date, datetime, time as dtime, timedelta
from typing import Iterable, List, Optional, Sequence, Tuple

# ==================== 中国法定节假日（商品期货休市） ====================
CN_HOLIDAYS = frozenset({
    # 2025
    "2025-01-01",
    "2025-01-28", "2025-01-29", "2025-01-30", "2025-01-31", "2025-02-03", "2025-02-04",
    "2025-04-04",
    "2025-05-01", "2025-05-02", "2025-05-05",
    "2025-06-02",
    "2025-10-01", "2025-10-02", "2025-10-03", "2025-10-06", "2025-10-07", "2025-10-08",
    # 2026
    "2026-01-01", "2026-01-02",
    "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20", "2026-02-23",
    "2026-04-06",
    "2026-05-01", "2026-05-04", "2026-05-05",
    "2026-06-19",
    "2026-09-25",
    "2026-10-01", "2026-10-02", "2026-10-05", "2026-10-06", "2026-10-07",
    # 2027
    "2027-01-01",
    "2027-02-05", "2027-02-08", "2027-02-09", "2027-02-10", "2027-02-11",
    "2027-04-05",
    "2027-05-03", "2027-05-04", "2027-05-05",
    "2027-06-09",
    "2027-09-15",
    "2027-10-01", "2027-10-04", "2027-10-05", "2027-10-06", "2027-10-07",
})

NIGHT_SESSION_START = dtime(21, 0)
SATURDAY_NIGHT_CUTOFF = dtime(2, 30)


def _coerce_date(value) -> date:
    """把 date / datetime / 'YYYY-MM-DD' / 'YYYYMMDD' 统一成 date。"""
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
    raise ValueError(f"无法解析日期: {value!r}（期望 YYYY-MM-DD 或 YYYYMMDD）")


def is_trading_day(d) -> bool:
    d = _coerce_date(d)
    if d.weekday() >= 5:
        return False
    return d.isoformat() not in CN_HOLIDAYS


def list_trading_days(start, end) -> List[date]:
    """返回 [start, end] 闭区间内的交易日（升序）。"""
    start_d = _coerce_date(start)
    end_d = _coerce_date(end)
    if end_d < start_d:
        return []
    out: List[date] = []
    cur = start_d
    while cur <= end_d:
        if is_trading_day(cur):
            out.append(cur)
        cur += timedelta(days=1)
    return out


def prev_trading_day(d, include_self: bool = False) -> date:
    d = _coerce_date(d)
    cur = d if include_self else d - timedelta(days=1)
    for _ in range(40):
        if is_trading_day(cur):
            return cur
        cur -= timedelta(days=1)
    raise RuntimeError(f"无法找到 {d} 之前的交易日（日历可能缺失）")


def next_trading_day(d, include_self: bool = False) -> date:
    d = _coerce_date(d)
    cur = d if include_self else d + timedelta(days=1)
    for _ in range(40):
        if is_trading_day(cur):
            return cur
        cur += timedelta(days=1)
    raise RuntimeError(f"无法找到 {d} 之后的交易日（日历可能缺失）")


# 节前夜盘关闭：节假日前一交易日当晚不开夜盘（夜盘归属下一交易日，假日无夜盘）。
# 集合元素为“夜盘不开的那个傍晚所在的交易日”，作为 flow_bridge / commodity_vix 的
# 单一事实源，避免多处各自维护节假日推断逻辑导致漂移。
NIGHT_CLOSED_EVES: frozenset = frozenset(prev_trading_day(h) for h in CN_HOLIDAYS)


def is_night_closed_eve(d) -> bool:
    """日期 d 当晚是否不开夜盘（d 是某个法定节假日前的最后一个交易日）。"""
    return _coerce_date(d) in NIGHT_CLOSED_EVES


def count_trading_days(start, end) -> int:
    """(start, end] 之间的交易日数量；end <= start 返回 0。"""
    start_d = _coerce_date(start)
    end_d = _coerce_date(end)
    if end_d <= start_d:
        return 0
    cnt = 0
    cur = start_d + timedelta(days=1)
    while cur <= end_d:
        if is_trading_day(cur):
            cnt += 1
        cur += timedelta(days=1)
    return cnt


def get_trading_day(dt: Optional[datetime] = None) -> date:
    """返回给定时刻归属的交易日。

    规则：
      - 交易日 21:00 之后 -> 下一个交易日（夜盘归属）
      - 周六 00:00~02:30 -> 下一个交易日（周五夜盘归属）
      - 其他非交易日 -> 最近一个已结束的交易日
    """
    now = dt or datetime.now()
    if isinstance(now, date) and not isinstance(now, datetime):
        now = datetime.combine(now, dtime(12, 0))
    d = now.date()
    t = now.time()

    if is_trading_day(d):
        if t >= NIGHT_SESSION_START:
            return next_trading_day(d)
        return d

    # 周六凌晨属于周五夜盘，归入下一个交易日（通常是周一）
    if d.weekday() == 5 and t <= SATURDAY_NIGHT_CUTOFF and is_trading_day(d - timedelta(days=1)):
        return next_trading_day(d)

    return prev_trading_day(d)


def get_trading_day_pair(dt: Optional[datetime] = None) -> Tuple[str, str, int]:
    """返回 (当前归属交易日 YYYYMMDD, 上一交易日 YYYYMMDD, 自然日跨度)。

    该签名与 options_bridge.get_trading_day_pair 兼容，便于新调度直接复用。
    """
    now = dt or datetime.now()
    cur_td = get_trading_day(now)
    prev_td = prev_trading_day(cur_td)
    gap = max(1, (cur_td - prev_td).days)
    return cur_td.strftime("%Y%m%d"), prev_td.strftime("%Y%m%d"), gap


def is_night_session(dt: Optional[datetime] = None) -> bool:
    """是否处于夜盘时段（21:00 ~ 次日 02:30）。仅用于状态提示，不参与定价。"""
    now = dt or datetime.now()
    t = now.time()
    return t >= NIGHT_SESSION_START or t <= SATURDAY_NIGHT_CUTOFF


def describe_calendar(start: str = "2025-01-01", end: str = "2027-12-31") -> dict:
    """日历自检信息，供 doctor / API 使用。"""
    days = list_trading_days(start, end)
    return {
        "start": start,
        "end": end,
        "tradingDays": len(days),
        "first": days[0].isoformat() if days else None,
        "last": days[-1].isoformat() if days else None,
        "holidays": len(CN_HOLIDAYS),
    }


if __name__ == "__main__":
    import json
    import sys

    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    print(json.dumps(describe_calendar(), ensure_ascii=False, indent=2))
