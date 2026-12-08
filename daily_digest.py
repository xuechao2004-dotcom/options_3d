"""
每日收盘数据推送（长图 + 飞书纯图片）
================================================
在原有「投顾机会推送 / 盘后复盘推送」之外，新增一条独立的收盘数据长图推送：
  - 仓单动态（data/ts/wr.js / receipt.jsonl）
  - 交割配对（options_bridge /api/delivery-match，GFEX / CZCE 单边口径）
  - 当日资金流向（8766 全合约加权净流）
  - 市场情绪（8766 /api/sentiment 三因子）
  - 商品 VIX 态势（8765 vix_scheduler）
  - 市场广度四象限（8766 资金行为分类）

设计约束：
1. 只读取本地既有数据资产与现有接口，不新增行情抓取口径，不改动任何金融计算逻辑。
2. 数据缺失时明确标注「数据暂缺 / 未就绪」，不伪造、不用仿真数据。
3. 飞书只发送图片消息（msg_type=image），不发送任何文字卡片。
4. 推送日志持久化到 data/daily_digest/push_log.jsonl，前端面板可查看。
"""

import glob
import io
import json
import math
import os
import re
import threading
import time
from datetime import datetime, date, timedelta
from typing import Dict, List, Optional, Tuple

import requests
from fastapi import Body, FastAPI
from fastapi.responses import FileResponse, JSONResponse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DIGEST_DIR = os.path.join(BASE_DIR, "data", "daily_digest")
IMAGE_DIR = os.path.join(DIGEST_DIR, "images")
LOG_PATH = os.path.join(DIGEST_DIR, "push_log.jsonl")
DEFAULT_TIME = "18:45"
KEEP_IMAGE_FILES = 60


# ----------------------------------------------------------------------
# 小工具
# ----------------------------------------------------------------------
def _sf(v, default=None) -> Optional[float]:
    try:
        f = float(v)
        if not math.isfinite(f):
            return default
        return f
    except Exception:
        return default


def _fmt_signed(v, digits: int = 2, suffix: str = "") -> str:
    f = _sf(v)
    if f is None:
        return "--"
    return f"{f:+.{digits}f}{suffix}"


def _fmt_num(v, digits: int = 2) -> str:
    f = _sf(v)
    if f is None:
        return "--"
    return f"{f:.{digits}f}"


def _fmt_int(v) -> str:
    f = _sf(v)
    if f is None:
        return "--"
    return f"{int(round(f)):,}"


def _fmt_yi(v) -> str:
    f = _sf(v)
    if f is None:
        return "--"
    return f"{f:+.2f}亿"


def _norm_date(s) -> str:
    s = str(s or "").strip()
    if re.fullmatch(r"\d{8}", s):
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return s[:19]


def _weekday_cn(d: date) -> str:
    return "周" + "一二三四五六日"[d.weekday()]


def _parse_hhmm(text: str) -> Optional[Tuple[int, int]]:
    m = re.match(r"^(\d{1,2}):(\d{2})$", str(text or "").strip())
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return hh, mm


class DailyDigestEngine:
    """每日收盘数据长图推送引擎（由 AdvisorEngine 持有）"""

    def __init__(self, host):
        self.host = host
        self.base_dir = getattr(host, "base_dir", BASE_DIR)
        self._lock = threading.Lock()
        self._running = False
        os.makedirs(IMAGE_DIR, exist_ok=True)

    # ------------------------------------------------------------------
    # 配置 / 状态
    # ------------------------------------------------------------------
    def _daily_cfg(self) -> dict:
        try:
            with self.host._cfg_lock:
                cfg = dict(self.host.config)
            dp = cfg.get("daily_push") or {}
            if not isinstance(dp, dict):
                dp = {}
        except Exception:
            dp = {}
        hhmm = str(dp.get("time") or DEFAULT_TIME)
        if not _parse_hhmm(hhmm):
            hhmm = DEFAULT_TIME
        return {
            "enabled": bool(dp.get("enabled", True)),
            "time": hhmm,
            "weekdays_only": bool(dp.get("weekdays_only", True)),
        }

    def _next_run(self, cfg: dict) -> Optional[str]:
        if not cfg.get("enabled"):
            return None
        parsed = _parse_hhmm(cfg.get("time") or DEFAULT_TIME)
        if not parsed:
            return None
        hh, mm = parsed
        now = datetime.now()
        for offset in range(0, 10):
            d = now.date() + timedelta(days=offset)
            try:
                day_ok = bool(self.host._is_push_day(d, {"weekdays_only": cfg.get("weekdays_only", True)}))
            except Exception:
                day_ok = d.weekday() < 5
            if not day_ok:
                continue
            dt = datetime(d.year, d.month, d.day, hh, mm)
            if dt > now:
                return dt.strftime("%Y-%m-%d %H:%M")
        return None

    def public_config(self) -> dict:
        cfg = self._daily_cfg()
        return {
            "enabled": cfg["enabled"],
            "time": cfg["time"],
            "weekdaysOnly": cfg["weekdays_only"],
            "nextRun": self._next_run(cfg),
        }

    def status(self) -> dict:
        cfg = self._daily_cfg()
        runs = self._read_logs(60)
        return {
            "ok": True,
            "enabled": cfg["enabled"],
            "time": cfg["time"],
            "weekdaysOnly": cfg["weekdays_only"],
            "nextRun": self._next_run(cfg),
            "running": bool(self._running),
            "lastRun": runs[0] if runs else None,
            "runs": runs,
            "logFile": LOG_PATH,
            "imageDir": IMAGE_DIR,
            "lastImage": self._latest_image(),
            "serverTime": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    def update_config(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            return {"ok": False, "error": "invalid_payload"}
        cur = self._daily_cfg()
        nxt = dict(cur)
        if "enabled" in payload:
            nxt["enabled"] = bool(payload.get("enabled"))
        if "weekdays_only" in payload:
            nxt["weekdays_only"] = bool(payload.get("weekdays_only"))
        if "time" in payload:
            parsed = _parse_hhmm(str(payload.get("time") or ""))
            if not parsed:
                return {"ok": False, "error": "时间格式需为 HH:MM"}
            nxt["time"] = f"{parsed[0]:02d}:{parsed[1]:02d}"
        res = self.host.update_config({"daily_push": nxt})
        if not res.get("ok"):
            return res
        return {"ok": True, "status": self.status()}

    # ------------------------------------------------------------------
    # 日志
    # ------------------------------------------------------------------
    def _append_log(self, entry: dict):
        try:
            os.makedirs(DIGEST_DIR, exist_ok=True)
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
        except Exception as e:
            print(f"[每日收盘/日志] 写入失败: {e}")

    def _read_logs(self, limit: int = 60) -> List[dict]:
        if not os.path.exists(LOG_PATH):
            return []
        out: List[dict] = []
        try:
            with open(LOG_PATH, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        if isinstance(obj, dict):
                            out.append(obj)
                    except Exception:
                        continue
        except Exception:
            return []
        return list(reversed(out[-limit:]))

    def _latest_image(self) -> Optional[dict]:
        try:
            files = sorted(
                glob.glob(os.path.join(IMAGE_DIR, "daily_digest_*.png")),
                key=lambda p: os.path.getmtime(p),
                reverse=True,
            )
        except Exception:
            files = []
        if not files:
            return None
        path = files[0]
        try:
            st = os.stat(path)
        except Exception:
            st = None
        return {
            "file": os.path.basename(path),
            "bytes": int(st.st_size) if st else None,
            "ts": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S") if st else None,
        }

    def _prune_images(self):
        try:
            files = sorted(
                glob.glob(os.path.join(IMAGE_DIR, "daily_digest_*.png")),
                key=lambda p: os.path.getmtime(p),
            )
            for path in files[:-KEEP_IMAGE_FILES]:
                try:
                    os.remove(path)
                except Exception:
                    pass
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 数据汇总
    # ------------------------------------------------------------------
    def _fetch_sentiment(self, flow: dict) -> dict:
        out = {
            "ok": False, "score": None, "regime": "数据暂缺", "timestamp": "--:--:--",
            "snapshotDate": "", "upCount": None, "downCount": None, "flatCount": None,
            "subScores": {}, "quadrants": {}, "sectors": [], "source": "unavailable",
            "ready": False,
        }
        try:
            r = requests.get("http://127.0.0.1:8766/api/sentiment", timeout=12)
            data = r.json()
            if data.get("ready"):
                out.update(data)
                out["ok"] = True
                out["source"] = "8766 /api/sentiment"
                return out
        except Exception as e:
            out["error"] = str(e)[:120]
        fallback = (flow or {}).get("sentiment") or {}
        if isinstance(fallback, dict) and (fallback.get("ready") or fallback.get("score") is not None):
            merged = dict(out)
            merged.update(fallback)
            merged["ok"] = True
            merged["ready"] = True
            merged["source"] = "8766 flow snapshot sentiment"
            return merged
        return out

    def _summarize_warehouse(self, wr: dict) -> dict:
        meta = getattr(self.host, "symbol_meta", {}) or {}
        p = wr.get("p") or {}
        data_date = wr.get("last")
        rows: List[dict] = []
        for sym, node in p.items():
            if not isinstance(node, dict):
                continue
            if meta and sym not in meta:
                continue
            ds = node.get("d") or []
            ws = node.get("w") or []
            cs = node.get("c") or []
            if not ds or not ws:
                continue
            rows.append({
                "symbol": sym,
                "name": (meta.get(sym) or {}).get("name") or sym,
                "exchange": node.get("ex") or (meta.get(sym) or {}).get("exchange") or "",
                "asOf": ds[-1],
                "isLatest": ds[-1] == data_date,
                "q": _sf(ws[-1]),
                "chg": _sf(cs[-1]) if cs else None,
                "unit": node.get("u") or "手",
                "z": None,
                "trend": "",
            })
        latest = [r for r in rows if r["isLatest"]]
        for r in latest:
            try:
                metric = self.host._warehouse_metric(r["symbol"]) or {}
            except Exception:
                metric = {}
            r["z"] = _sf(metric.get("z"))
            r["trend"] = metric.get("trend") or ""
        inc = sorted([r for r in latest if (r.get("chg") or 0) > 0], key=lambda r: -(r.get("chg") or 0))
        dec = sorted([r for r in latest if (r.get("chg") or 0) < 0], key=lambda r: (r.get("chg") or 0))
        alerts = [r for r in latest if r.get("z") is not None and abs(r["z"]) >= 1.5]
        return {
            "ok": bool(rows),
            "dataDate": data_date,
            "total": len(rows),
            "latestCount": len(latest),
            "staleCount": max(0, len(rows) - len(latest)),
            "incCount": len(inc),
            "decCount": len(dec),
            "alertCount": len(alerts),
            "topInc": inc[:5],
            "topDec": dec[:5],
            "rows": rows,
        }

    def _fetch_delivery(self) -> dict:
        fn = (getattr(self.host, "deps", {}) or {}).get("get_delivery_match")
        try:
            if callable(fn):
                data = fn()
            else:
                r = requests.get("http://127.0.0.1:8765/api/delivery-match", timeout=60)
                data = r.json()
        except Exception as e:
            return {
                "ok": False, "error": str(e)[:160], "itemsCount": 0, "byExchange": {},
                "top": [], "asOf": None, "month": "", "partial": False, "errors": [str(e)[:160]],
            }
        if not isinstance(data, dict):
            return {"ok": False, "error": "invalid_payload", "itemsCount": 0, "byExchange": {}, "top": []}
        items = data.get("items") or []
        by_ex: Dict[str, dict] = {}
        for it in items:
            ex = str(it.get("exchange") or "--")
            agg = by_ex.setdefault(ex, {
                "exchange": ex, "count": 0, "monthMatched": 0,
                "todayMatched": 0, "monthDelivered": 0, "hasDelivered": False,
            })
            agg["count"] += 1
            agg["monthMatched"] += int(_sf(it.get("monthMatched"), 0) or 0)
            agg["todayMatched"] += int(_sf(it.get("todayMatched"), 0) or 0)
            if it.get("monthDelivered") is not None:
                agg["hasDelivered"] = True
                agg["monthDelivered"] += int(_sf(it.get("monthDelivered"), 0) or 0)
        top = []
        for it in sorted(items, key=lambda x: -(int(_sf(x.get("monthMatched"), 0) or 0)))[:8]:
            top.append({
                "exchange": it.get("exchange"),
                "symbol": it.get("symbol"),
                "name": it.get("name") or it.get("variety") or it.get("symbol"),
                "contract": it.get("contract"),
                "monthMatched": it.get("monthMatched"),
                "todayMatched": it.get("todayMatched"),
                "monthDelivered": it.get("monthDelivered"),
                "warehouseQty": it.get("warehouseQty"),
                "warehouseUnit": it.get("warehouseUnit"),
                "warehouseChg": it.get("warehouseChg"),
                "warehouseAsOf": it.get("warehouseAsOf"),
            })
        return {
            "ok": bool(data.get("ok")),
            "partial": bool(data.get("partial")),
            "asOf": data.get("asOfDate"),
            "month": data.get("month") or "",
            "itemsCount": len(items),
            "byExchange": by_ex,
            "top": top,
            "errors": (data.get("errors") or [])[:5],
            "source": data.get("source") or "",
            "unitNote": data.get("unitNote") or "",
        }

    def collect(self) -> dict:
        now = datetime.now()
        today = now.date()
        errors: List[str] = []

        flow = {"ok": False, "symbols": {}, "sectors": [], "asOf": None, "tradingDay": None}
        try:
            flow = self.host._fetch_flow() or flow
        except Exception as e:
            errors.append(f"资金流: {str(e)[:100]}")

        sentiment = self._fetch_sentiment(flow)

        vix = {}
        try:
            vix = self.host._fetch_vix() or {}
        except Exception as e:
            errors.append(f"VIX: {str(e)[:100]}")

        warehouse = {"ok": False, "rows": [], "topInc": [], "topDec": []}
        try:
            wr = self.host._load_wr() or {}
            warehouse = self._summarize_warehouse(wr)
        except Exception as e:
            errors.append(f"仓单: {str(e)[:100]}")

        delivery = self._fetch_delivery()
        if not delivery.get("ok"):
            errors.append(f"交割配对: {delivery.get('error') or '数据暂缺'}")

        # 资金流板块 + 品种排行
        flow_syms = flow.get("symbols") or {}
        sector_rows: List[dict] = []
        for s in flow.get("sectors") or []:
            net = _sf(s.get("netFlowYi"))
            if net is None:
                continue
            sector_rows.append({
                "sector": s.get("sector") or "--",
                "netFlowYi": net,
                "totalDepositYi": _sf(s.get("totalDepositYi")),
                "symbolCount": s.get("symbolCount"),
            })
        if not sector_rows and flow_syms:
            agg: Dict[str, dict] = {}
            for s in flow_syms.values():
                sec = s.get("sector") or "其他"
                slot = agg.setdefault(sec, {"sector": sec, "netFlowYi": 0.0, "totalDepositYi": 0.0, "symbolCount": 0})
                slot["netFlowYi"] += _sf(s.get("netFlowYi"), 0.0) or 0.0
                slot["totalDepositYi"] += _sf(s.get("totalCapYi"), 0.0) or 0.0
                slot["symbolCount"] += 1
            sector_rows = list(agg.values())
        sector_rows.sort(key=lambda x: x["netFlowYi"], reverse=True)
        market_total = sum(x["netFlowYi"] for x in sector_rows) if sector_rows else sum(
            _sf(s.get("netFlowYi"), 0.0) or 0.0 for s in flow_syms.values()
        )

        symbol_rows = []
        for s in flow_syms.values():
            symbol_rows.append({
                "symbol": s.get("symbol") or "--",
                "name": s.get("name") or s.get("symbol") or "--",
                "sector": s.get("sector") or "",
                "chgPct": _sf(s.get("chgPct")),
                "netFlowYi": _sf(s.get("netFlowYi")),
                "nature": s.get("nature") or "",
            })
        top_in = sorted([s for s in symbol_rows if (s.get("netFlowYi") or 0) > 0],
                        key=lambda s: -(s.get("netFlowYi") or 0))[:5]
        top_out = sorted([s for s in symbol_rows if (s.get("netFlowYi") or 0) < 0],
                         key=lambda s: (s.get("netFlowYi") or 0))[:5]

        vix_asof = vix.get("asOf") or vix.get("timestamp")
        if re.fullmatch(r"\d{2}:\d{2}(:\d{2})?", str(vix_asof or "")):
            vix_asof = f"{today.isoformat()} {vix_asof}"
        as_of = {
            "warehouse": _norm_date(warehouse.get("dataDate")),
            "delivery": _norm_date(delivery.get("asOf")),
            "flow": _norm_date(flow.get("asOf") or flow.get("tradingDay")),
            "sentiment": _norm_date(
                " ".join([str(sentiment.get("snapshotDate") or ""), str(sentiment.get("timestamp") or "")]).strip()
            ),
            "vix": _norm_date(vix_asof),
        }

        return {
            "generatedAt": now.strftime("%Y-%m-%d %H:%M:%S"),
            "tradeDate": today.isoformat(),
            "weekday": _weekday_cn(today),
            "asOf": as_of,
            "flow": {
                "ok": bool(flow.get("ok")),
                "marketTotalYi": market_total,
                "sectors": sector_rows,
                "topIn": top_in,
                "topOut": top_out,
                "tradingDay": _norm_date(flow.get("tradingDay")),
                "source": flow.get("source") or "unavailable",
                "note": flow.get("note") or "",
            },
            "sentiment": sentiment,
            "vix": vix,
            "warehouse": warehouse,
            "delivery": delivery,
            "errors": errors,
        }

    # ------------------------------------------------------------------
    # 长图渲染
    # ------------------------------------------------------------------
    @staticmethod
    def _font_path(bold: bool = False) -> Optional[str]:
        candidates = [
            r"C:\Windows\Fonts\msyhbd.ttc" if bold else r"C:\Windows\Fonts\msyh.ttc",
            r"C:\Windows\Fonts\msyh.ttc",
            r"C:\Windows\Fonts\simhei.ttf",
            "/System/Library/Fonts/PingFang.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        ]
        for p in candidates:
            if os.path.exists(p):
                return p
        return None

    def _load_font(self, size: int, bold: bool = False):
        from PIL import ImageFont
        path = self._font_path(bold)
        if path:
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
        return ImageFont.load_default()

    @staticmethod
    def _text_w(draw, text, font) -> int:
        try:
            box = draw.textbbox((0, 0), str(text), font=font)
            return int(box[2] - box[0])
        except Exception:
            return len(str(text)) * 10

    def _fit_font(self, draw, text: str, max_w: int, base_size: int, bold: bool = True):
        size = base_size
        while size > 11:
            font = self._load_font(size, bold)
            if self._text_w(draw, text, font) <= max_w:
                return font
            size -= 1
        return self._load_font(size, bold)

    def _truncate(self, draw, text: str, font, max_w: int) -> str:
        s = str(text or "")
        if self._text_w(draw, s, font) <= max_w:
            return s
        while s and self._text_w(draw, s + "…", font) > max_w:
            s = s[:-1]
        return s + "…"

    def _wrap(self, draw, text: str, font, max_w: int) -> List[str]:
        out: List[str] = []
        for para in str(text or "").split("\n"):
            line = ""
            for ch in para:
                if self._text_w(draw, line + ch, font) <= max_w:
                    line += ch
                else:
                    if line:
                        out.append(line)
                    line = ch
            out.append(line)
        return out

    def build_image(self, payload: dict) -> Tuple[Optional[bytes], str]:
        try:
            from PIL import Image, ImageDraw, ImageFilter
        except Exception as e:
            return None, f"Pillow 未安装：{e}"
        try:
            W, H = 1080, 4400
            img = Image.new("RGB", (W, H), (7, 16, 31))
            draw = ImageDraw.Draw(img)
            top, mid, bottom = (7, 16, 31), (10, 22, 40), (6, 11, 20)
            for y in range(H):
                t = y / max(1, H - 1)
                if t < 0.55:
                    u = t / 0.55
                    c = tuple(int(top[i] + (mid[i] - top[i]) * u) for i in range(3))
                else:
                    u = (t - 0.55) / 0.45
                    c = tuple(int(mid[i] + (bottom[i] - mid[i]) * u) for i in range(3))
                draw.line([(0, y), (W, y)], fill=c)
            try:
                glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
                gd = ImageDraw.Draw(glow)
                gd.ellipse([W * 0.52, -360, W * 1.18, 560], fill=(75, 197, 244, 18))
                glow = glow.filter(ImageFilter.GaussianBlur(140))
                img = Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB")
                draw = ImageDraw.Draw(img)
            except Exception:
                pass
            for gy in range(120, H, 96):
                draw.line([(0, gy), (W, gy)], fill=(13, 22, 37), width=1)

            white = (248, 250, 252)
            gray = (148, 163, 184)
            muted = (100, 116, 139)
            line_col = (30, 42, 64)
            gold = (217, 180, 94)
            green = (52, 211, 153)
            red = (248, 113, 113)
            amber = (251, 191, 36)
            blue = (75, 197, 244)
            pink = (234, 90, 168)
            mint = (99, 227, 200)
            violet = (196, 181, 253)

            f_brand = self._load_font(16, False)
            f_title = self._load_font(50, True)
            f_sub = self._load_font(20, False)
            f_kpi_k = self._load_font(14, False)
            f_kpi_v = self._load_font(34, True)
            f_kpi_s = self._load_font(12, False)
            f_sec = self._load_font(27, True)
            f_no = self._load_font(18, True)
            f_sec_sub = self._load_font(13, False)
            f_card_t = self._load_font(17, True)
            f_body = self._load_font(15, False)
            f_body_b = self._load_font(15, True)
            f_small = self._load_font(12, False)
            f_note = self._load_font(11, False)

            X0, X1 = 56, 1024
            CW = X1 - X0

            def card(x, y, w, h, fill=(16, 25, 41), outline=(35, 49, 73), radius=14):
                draw.rounded_rectangle([x, y, x + w, y + h], radius=radius, fill=fill, outline=outline, width=1)

            def section(y, no, title, sub=""):
                draw.text((X0, y), no, font=f_no, fill=gold, anchor="lt")
                draw.text((X0 + 40, y - 2), title, font=f_sec, fill=white, anchor="lt")
                if sub:
                    draw.text((X0 + 40, y + 34), sub, font=f_sec_sub, fill=muted, anchor="lt")
                draw.line([(X0, y + 58), (X1, y + 58)], fill=line_col, width=1)
                return y + 76

            def draw_bar(x, y, w, h, ratio, color, bg=(24, 34, 52)):
                draw.rounded_rectangle([x, y, x + w, y + h], radius=h / 2, fill=bg)
                fill_w = max(0, min(w, int(w * ratio)))
                if fill_w > 0:
                    draw.rounded_rectangle([x, y, x + fill_w, y + h], radius=h / 2, fill=color)

            # ---------------- 页头 ----------------
            draw.text((X0, 44), "QUANT v6 · COMMODITY INTELLIGENCE", font=f_brand, fill=(226, 232, 240), anchor="lt")
            draw.text((X1, 44), payload.get("generatedAt") or "", font=f_brand, fill=(226, 232, 240), anchor="rt")
            draw.text((X0, 84), "每日收盘数据速递", font=f_title, fill=white, anchor="lt")
            draw.text((X0, 152),
                      f"交易日 {payload.get('tradeDate')}（{payload.get('weekday')}） · 仓单 / 交割配对 / 资金流向 / 情绪 × VIX / 市场广度四象限",
                      font=f_sub, fill=(190, 205, 225), anchor="lt")

            line_layer = Image.new("RGBA", (X1 - X0, 4), (0, 0, 0, 0))
            ld = ImageDraw.Draw(line_layer)
            for x in range(X1 - X0):
                alpha = int(255 * max(0.0, 1.0 - x / float(X1 - X0)))
                ld.point((x, 0), fill=(217, 180, 94, alpha))
                ld.point((x, 1), fill=(217, 180, 94, int(alpha * 0.6)))
            img.paste(line_layer, (X0, 194), line_layer)
            draw = ImageDraw.Draw(img)

            # ---------------- KPI ----------------
            sent = payload.get("sentiment") or {}
            vix = payload.get("vix") or {}
            flow = payload.get("flow") or {}
            sub_scores = sent.get("subScores") or {}
            score = _sf(sent.get("score"))
            score_color = red if (score or 0) >= 62 else (blue if (score or 0) <= 38 else amber)
            cvix = _sf(vix.get("cvix"))
            vix_color = red if (cvix or 0) >= 30 else (amber if (cvix or 0) >= 22 else mint)
            market_total = _sf(flow.get("marketTotalYi"))
            flow_color = red if (market_total or 0) >= 0 else blue
            la = ((sent.get("quadrants") or {}).get("long_add") or {}).get("count")
            sa = ((sent.get("quadrants") or {}).get("short_add") or {}).get("count")

            kpis = [
                ("市场情绪", _fmt_num(score, 1), sent.get("regime") or "数据暂缺",
                 f"涨跌 {_fmt_num(sub_scores.get('priceMomentum'),1)} · 行为 {_fmt_num(sub_scores.get('capitalBehavior'),1)} · 广度 {_fmt_num(sub_scores.get('marketBreadth'),1)}",
                 score_color),
                ("商品 VIX", _fmt_num(cvix, 2), vix.get("regime") or "数据暂缺",
                 f"Δ{_fmt_signed(vix.get('deltaCvix'),2)} · 覆盖 {vix.get('coverage') or '--'}", vix_color),
                ("加权全合约净流", _fmt_yi(market_total), "沉淀 2x · 双边口径",
                 f"上涨 {sent.get('upCount') if sent.get('upCount') is not None else '--'} / 下跌 {sent.get('downCount') if sent.get('downCount') is not None else '--'}",
                 flow_color),
                ("资金行为", f"{la if la is not None else '--'} 多 / {sa if sa is not None else '--'} 空", "增仓品种对比",
                 f"市场广度分 {_fmt_num(sub_scores.get('marketBreadth'),1)} · 平盘 {sent.get('flatCount') if sent.get('flatCount') is not None else '--'}",
                 violet),
            ]
            ky = 220
            gap = 8
            kw = int((CW - gap * 3) / 4)
            kh = 148
            for i, (label, value, sub, extra, color) in enumerate(kpis):
                x = X0 + i * (kw + gap)
                card(x, ky, kw, kh)
                draw.text((x + 16, ky + 16), label, font=f_kpi_k, fill=gray, anchor="lt")
                vf = self._fit_font(draw, value, kw - 32, 34, True)
                draw.text((x + 16, ky + 42), value, font=vf, fill=color, anchor="lt")
                draw.text((x + 16, ky + 84), self._truncate(draw, sub, f_small, kw - 32), font=f_small, fill=white, anchor="lt")
                draw.text((x + 16, ky + 110), self._truncate(draw, extra, f_small, kw - 32), font=f_small, fill=muted, anchor="lt")

            as_of = payload.get("asOf") or {}
            fresh = (
                f"数据截取：仓单 {as_of.get('warehouse') or '--'} · 交割配对 {as_of.get('delivery') or '--'}"
                f" · 资金/情绪 {as_of.get('flow') or '--'} · VIX {as_of.get('vix') or '--'}"
            )
            draw.text((X0, ky + kh + 14), fresh, font=f_small, fill=muted, anchor="lt")

            y = ky + kh + 52

            # ---------------- 01 情绪 × VIX ----------------
            y = section(y, "01", "情绪 × VIX 态势",
                        "情绪三因子 = 加权涨跌 40% + 资金行为 35% + 市场广度 25% · VIX 为 30D 恒定方差插值")
            cw2 = int((CW - 16) / 2)
            ch = 196
            # 左：情绪
            card(X0, y, cw2, ch)
            draw.text((X0 + 18, y + 14), "市场情绪", font=f_card_t, fill=white, anchor="lt")
            sv = f"{_fmt_num(score,1)} / {sent.get('regime') or '数据暂缺'}"
            draw.text((X0 + cw2 - 18, y + 14), sv, font=self._fit_font(draw, sv, cw2 - 140, 18, True),
                      fill=score_color, anchor="rt")
            factors = [
                ("加权涨跌", _sf(sub_scores.get("priceMomentum")), blue),
                ("资金行为", _sf(sub_scores.get("capitalBehavior")), pink),
                ("市场广度", _sf(sub_scores.get("marketBreadth")), mint),
            ]
            fy = y + 52
            for name, val, color in factors:
                draw.text((X0 + 18, fy + 4), name, font=f_small, fill=gray, anchor="lt")
                draw.text((X0 + 190, fy + 2), _fmt_num(val, 1), font=f_body_b, fill=white, anchor="lt")
                draw_bar(X0 + 250, fy + 5, cw2 - 268, 10, max(0.02, min(1.0, (val or 0) / 100.0)), color)
                fy += 38
            draw.text((X0 + 18, y + ch - 34),
                      f"上涨 {sent.get('upCount') if sent.get('upCount') is not None else '--'} · 下跌 {sent.get('downCount') if sent.get('downCount') is not None else '--'}"
                      f" · 平盘 {sent.get('flatCount') if sent.get('flatCount') is not None else '--'}"
                      f" · 采样 {sent.get('timestamp') or '--'}",
                      font=f_small, fill=muted, anchor="lt")

            # 右：VIX
            x2 = X0 + cw2 + 16
            card(x2, y, cw2, ch)
            draw.text((x2 + 18, y + 14), "商品 VIX", font=f_card_t, fill=white, anchor="lt")
            draw.text((x2 + cw2 - 18, y + 14), vix.get("regime") or "数据暂缺", font=f_body_b, fill=vix_color, anchor="rt")
            draw.text((x2 + 18, y + 48), _fmt_num(cvix, 2), font=self._load_font(40, True), fill=vix_color, anchor="lt")
            draw.text((x2 + 150, y + 70),
                      f"Δ{_fmt_signed(vix.get('deltaCvix'), 2)} · 覆盖 {vix.get('coverage') or '--'}",
                      font=f_small, fill=gray, anchor="lt")
            sec_vix = list(vix.get("sectors") or [])
            if not sec_vix:
                sec_vix = [
                    {"sector": k, "vix": (v or {}).get("vix"), "weightPct": (v or {}).get("weightPct")}
                    for k, v in (vix.get("sectorMap") or {}).items()
                ]
            sec_vix = sorted(sec_vix, key=lambda s: -(_sf(s.get("vix"), 0) or 0))[:3]
            sy = y + 112
            if sec_vix:
                for s in sec_vix:
                    nm = str(s.get("sector") or "--")
                    val = _fmt_num(s.get("vix"), 2)
                    wp = _fmt_num(s.get("weightPct"), 1)
                    draw.text((x2 + 18, sy), self._truncate(draw, nm, f_small, 130), font=f_small, fill=gray, anchor="lt")
                    draw.text((x2 + 160, sy), val, font=f_body_b, fill=white, anchor="lt")
                    draw.text((x2 + cw2 - 18, sy), f"权重 {wp}%", font=f_small, fill=muted, anchor="rt")
                    sy += 26
            else:
                draw.text((x2 + 18, sy), "板块 VIX 数据暂缺", font=f_small, fill=muted, anchor="lt")

            # 情绪 × VIX 信号
            signal = "中性观察 · 等待确认"
            if score is not None:
                if score <= 38 and (cvix or 0) >= 24:
                    signal = "弱情绪 + 升波 · 尾部保护"
                elif score >= 62 and (cvix or 0) >= 24:
                    signal = "强情绪 + 升波 · 严控追涨"
                elif score >= 62 and (cvix or 0) < 24:
                    signal = "强情绪 + 低波 · 顺势观察"
                elif score <= 38 and (cvix or 0) < 24:
                    signal = "弱情绪 + 低波 · 防波动扩张"
            draw.text((X0, y + ch + 10), f"情绪 × VIX 信号：{signal}", font=f_body_b, fill=amber, anchor="lt")
            y = y + ch + 42

            # ---------------- 02 市场广度四象限 ----------------
            y = section(y, "02", "市场广度四象限",
                        "资金行为分类：品种数 / 资金占比 / 净流（8766 真实 ΔOI，不含回补估算）")
            quadrants = sent.get("quadrants") or {}
            q_meta = [
                ("long_add", "▲ 增仓上涨（多增）", "主动多头进攻", red),
                ("short_add", "▼ 增仓下跌（空增）", "主动空头打压", blue),
                ("short_cover", "◆ 减仓上涨（空平）", "空头回补", amber),
                ("long_cover", "◆ 减仓下跌（多平）", "多头止盈/止损", green),
            ]
            qw = int((CW - 16) / 2)
            qh = 186
            qy0 = y
            for idx, (key, title, sub, color) in enumerate(q_meta):
                qx = X0 + (idx % 2) * (qw + 16)
                qy = qy0 + (idx // 2) * (qh + 12)
                q = quadrants.get(key) or {}
                card(qx, qy, qw, qh)
                draw.text((qx + 18, qy + 14), title, font=f_card_t, fill=color, anchor="lt")
                draw.text((qx + qw - 18, qy + 16),
                          f"{q.get('count') if q.get('count') is not None else '--'} 品种 · 占比 {_fmt_num(q.get('capSharePct'),1)}%",
                          font=f_small, fill=gray, anchor="rt")
                draw.text((qx + 18, qy + 46), _fmt_yi(q.get("flowYi")), font=self._load_font(24, True), fill=color, anchor="lt")
                draw.text((qx + 18, qy + 82), sub, font=f_small, fill=muted, anchor="lt")
                items = (q.get("items") or [])[:3]
                iy = qy + 106
                if items:
                    for it in items:
                        txt = f"{it.get('symbol')} {it.get('name') or ''}"
                        draw.text((qx + 18, iy), self._truncate(draw, txt, f_small, qw - 190), font=f_small, fill=white, anchor="lt")
                        chg = _sf(it.get("chgPct"))
                        chg_txt = f"{chg:+.2f}%" if chg is not None else "--"
                        draw.text((qx + qw - 18, iy), chg_txt, font=f_small,
                                  fill=red if (chg or 0) >= 0 else blue, anchor="rt")
                        iy += 25
                else:
                    draw.text((qx + 18, iy), "该象限暂无品种", font=f_small, fill=muted, anchor="lt")
            y = qy0 + 2 * qh + 12 + 18

            # ---------------- 03 当日资金流向 ----------------
            y = section(y, "03", "当日资金流向",
                        f"全合约加权净流（沉淀 2x · 双边） · 数据日 {flow.get('tradingDay') or '--'} · 仅真实 ΔOI")
            sectors = flow.get("sectors") or []
            if sectors:
                max_abs = max(0.5, max(abs(_sf(s.get("netFlowYi"), 0) or 0) for s in sectors))
                zero_x = X0 + 500
                max_half = 300
                sy = y
                for s in sectors:
                    v = _sf(s.get("netFlowYi"), 0) or 0
                    draw.text((X0, sy + 3), self._truncate(draw, s.get("sector") or "--", f_body, 150),
                              font=f_body, fill=gray, anchor="lt")
                    w = int(abs(v) / max_abs * max_half)
                    if v >= 0:
                        draw.rounded_rectangle([zero_x + 2, sy + 4, zero_x + max(2, w), sy + 18], radius=4, fill=red)
                    else:
                        draw.rounded_rectangle([zero_x - max(2, w), sy + 4, zero_x - 2, sy + 18], radius=4, fill=blue)
                    draw.text((X1, sy + 2), _fmt_yi(v), font=f_body_b,
                              fill=red if v >= 0 else blue, anchor="rt")
                    sy += 30
                draw.line([(zero_x, y - 4), (zero_x, sy - 8)], fill=(52, 68, 96), width=1)
                y = sy + 10
            else:
                draw.text((X0, y), "资金流板块数据暂缺（8766 未就绪或缓存未加载）", font=f_body, fill=muted, anchor="lt")
                y += 34

            # Top 流入 / 流出
            lw = int((CW - 16) / 2)
            for col, (title, arr, color) in enumerate([
                ("净流入 Top5", flow.get("topIn") or [], red),
                ("净流出 Top5", flow.get("topOut") or [], blue),
            ]):
                x = X0 + col * (lw + 16)
                draw.text((x, y), title, font=f_body_b, fill=color, anchor="lt")
                iy = y + 28
                if arr:
                    for it in arr[:5]:
                        txt = f"{it.get('symbol')} {it.get('name') or ''}"
                        draw.text((x, iy), self._truncate(draw, txt, f_small, 220), font=f_small, fill=white, anchor="lt")
                        draw.text((x + lw - 16, iy), _fmt_yi(it.get("netFlowYi")), font=f_small,
                                  fill=red if (_sf(it.get("netFlowYi"), 0) or 0) >= 0 else blue, anchor="rt")
                        iy += 26
                else:
                    draw.text((x, iy), "暂无数据", font=f_small, fill=muted, anchor="lt")
                    iy += 26
            y = y + 28 + 5 * 26 + 16

            # ---------------- 04 仓单动态 ----------------
            wh = payload.get("warehouse") or {}
            y = section(y, "04", "仓单动态",
                        f"数据日 {wh.get('dataDate') or '--'} · wr.js / receipt.jsonl · 当日更新 {wh.get('latestCount') or 0} 品种")
            draw.text((X0, y),
                      f"累库 {wh.get('incCount') or 0} 家 · 去库 {wh.get('decCount') or 0} 家"
                      f" · 加速异动 {wh.get('alertCount') or 0} 家"
                      f" · 未更新 {wh.get('staleCount') or 0} 家",
                      font=f_body_b, fill=amber, anchor="lt")
            wy = y + 34
            own_w = int((CW - 16) / 2)
            for col, (title, arr, color) in enumerate([
                ("累库 Top5", wh.get("topInc") or [], red),
                ("去库 Top5", wh.get("topDec") or [], blue),
            ]):
                x = X0 + col * (own_w + 16)
                draw.text((x, wy), title, font=f_body_b, fill=color, anchor="lt")
                iy = wy + 28
                if arr:
                    for r in arr:
                        left = f"{r.get('symbol')} {r.get('name') or ''} · {_fmt_int(r.get('q'))}{r.get('unit') or ''}"
                        draw.text((x, iy), self._truncate(draw, left, f_small, own_w - 180), font=f_small, fill=white, anchor="lt")
                        right = f"{_fmt_signed(r.get('chg'),0)}"
                        if r.get("z") is not None:
                            right += f" · z{r['z']:+.1f}"
                        if r.get("z") is not None and abs(r["z"]) >= 1.5:
                            right += " !"
                        draw.text((x + own_w - 16, iy), right, font=f_small, fill=color, anchor="rt")
                        iy += 28
                else:
                    draw.text((x, iy), "暂无数据", font=f_small, fill=muted, anchor="lt")
                    iy += 28
            y = wy + 28 + 5 * 28 + 6
            draw.text((X0, y), "注：仓单单位随品种（吨 / 手 / 张），不跨品种加总；z 为近 14 日增减 z-score，|z| ≥ 1.5 标记为加速异动。",
                      font=f_note, fill=muted, anchor="lt")
            y += 30

            # ---------------- 05 交割配对 ----------------
            dl = payload.get("delivery") or {}
            y = section(y, "05", "交割配对",
                        f"GFEX / CZCE · 单边口径 · 数据日 {dl.get('asOf') or '--'} · 共 {dl.get('itemsCount') or 0} 个合约")
            by_ex = dl.get("byExchange") or {}
            ex_keys = [k for k in ("GFEX", "CZCE") if k in by_ex] or list(by_ex.keys())
            if ex_keys:
                exw = int((CW - 16 * (len(ex_keys) - 1)) / len(ex_keys))
                for i, ex in enumerate(ex_keys):
                    exx = X0 + i * (exw + 16)
                    agg = by_ex.get(ex) or {}
                    card(exx, y, exw, 88)
                    draw.text((exx + 16, y + 12), f"{ex} 配对", font=f_card_t, fill=white, anchor="lt")
                    draw.text((exx + 16, y + 42),
                              f"月配对 {_fmt_int(agg.get('monthMatched'))} 手 · 今日 {_fmt_int(agg.get('todayMatched'))} 手",
                              font=f_small, fill=gray, anchor="lt")
                    extra = f"{agg.get('count') or 0} 个合约"
                    if agg.get("hasDelivered"):
                        extra += f" · 月已交割 {_fmt_int(agg.get('monthDelivered'))} 手"
                    draw.text((exx + exw - 16, y + 64), extra, font=f_small, fill=muted, anchor="rt")
                y += 100
            else:
                draw.text((X0, y), "交割配对数据暂缺（交易所文件尚未生成或接口不可达）", font=f_body, fill=muted, anchor="lt")
                y += 34

            top = dl.get("top") or []
            if top:
                draw.text((X0, y + 2), "合约", font=f_small, fill=muted, anchor="lt")
                draw.text((X0 + 160, y + 2), "品种", font=f_small, fill=muted, anchor="lt")
                draw.text((X0 + 320, y + 2), "交易所", font=f_small, fill=muted, anchor="lt")
                draw.text((X0 + 560, y + 2), "月配对", font=f_small, fill=muted, anchor="rt")
                draw.text((X0 + 680, y + 2), "今日", font=f_small, fill=muted, anchor="rt")
                draw.text((X1, y + 2), "仓单", font=f_small, fill=muted, anchor="rt")
                y += 26
                draw.line([(X0, y - 4), (X1, y - 4)], fill=line_col, width=1)
                for it in top[:6]:
                    draw.text((X0, y), self._truncate(draw, it.get("contract") or "--", f_small, 140),
                              font=f_small, fill=white, anchor="lt")
                    draw.text((X0 + 160, y), self._truncate(draw, it.get("name") or "--", f_small, 140),
                              font=f_small, fill=gray, anchor="lt")
                    draw.text((X0 + 320, y), str(it.get("exchange") or "--"), font=f_small, fill=muted, anchor="lt")
                    draw.text((X0 + 560, y), _fmt_int(it.get("monthMatched")), font=f_small, fill=white, anchor="rt")
                    draw.text((X0 + 680, y), _fmt_int(it.get("todayMatched")), font=f_small, fill=amber, anchor="rt")
                    whq = it.get("warehouseQty")
                    wh_txt = f"{_fmt_int(whq)}{it.get('warehouseUnit') or ''}" if whq is not None else "--"
                    draw.text((X1, y), wh_txt, font=f_small, fill=gray, anchor="rt")
                    y += 30
                y += 8
            else:
                draw.text((X0, y), "暂无配对明细", font=f_small, fill=muted, anchor="lt")
                y += 30
            note = "注：配对量为交易所原表单边口径；广期所仓单按吨/克，郑商所仓单取本地 receipt.jsonl（张/手）。"
            if dl.get("partial"):
                note += " 部分交易所文件尚未生成，已标注 partial。"
            draw.text((X0, y), note, font=f_note, fill=muted, anchor="lt")
            y += 26
            if dl.get("errors"):
                err_txt = "；".join(str(e) for e in (dl.get("errors") or [])[:2])
                draw.text((X0, y), self._truncate(draw, "异常：" + err_txt, f_note, CW), font=f_note, fill=amber, anchor="lt")
                y += 24

            # ---------------- 页脚 ----------------
            y += 10
            draw.line([(X0, y), (X1, y)], fill=line_col, width=1)
            y += 16
            footer = (
                "数据口径：资金为全合约加权沉淀 2x 双边净流；情绪三因子 = 加权涨跌 40% + 资金行为 35% + 市场广度 25%；"
                "VIX 为 30D 恒定方差插值；仓单单位随品种，不跨品种加总；交割配对为交易所单边口径。\n"
                "数据源：8766 资金 / 情绪 · 8765 商品 VIX 与五所官方 EOD · data/ts/wr 仓单缓存 · GFEX / CZCE 交割配对。\n"
                "缺失数据均已明确标注「数据暂缺 / 未就绪」，不使用仿真数据填充。本内容由本地量化工作台自动生成，"
                "仅用于内部研究参考，不构成投资建议。"
            )
            for ln in self._wrap(draw, footer, f_note, CW):
                draw.text((X0, y), ln, font=f_note, fill=muted, anchor="lt")
                y += 18
            if payload.get("errors"):
                err_line = "本次采集异常：" + "；".join(str(e) for e in payload.get("errors")[:3])
                draw.text((X0, y + 4), self._truncate(draw, err_line, f_note, CW), font=f_note, fill=amber, anchor="lt")
                y += 26

            y_end = min(H, y + 26)
            img = img.crop((0, 0, W, y_end))
            buf = io.BytesIO()
            img.save(buf, format="PNG", optimize=True)
            return buf.getvalue(), f"{W}x{y_end}"
        except Exception as e:
            return None, f"长图渲染失败：{str(e)[:160]}"

    # ------------------------------------------------------------------
    # 飞书纯图片推送
    # ------------------------------------------------------------------
    def push_image(self, png: bytes) -> dict:
        try:
            with self.host._cfg_lock:
                cfg = dict(self.host.config)
        except Exception as e:
            return {"ok": False, "error": f"配置读取失败: {e}"}
        webhook = str(cfg.get("webhook") or "").strip()
        secret = str(cfg.get("secret") or "").strip()
        app_id = str(cfg.get("app_id") or "").strip()
        app_secret = str(cfg.get("app_secret") or "").strip()
        if not webhook:
            return {"ok": False, "error": "未配置飞书 Webhook URL"}
        if not (app_id and app_secret):
            return {"ok": False, "error": "未配置 app_id/app_secret，无法上传长图（图片消息必须走 im/v1/images）"}
        if not png:
            return {"ok": False, "error": "长图为空"}
        if len(png) > 10 * 1024 * 1024:
            return {"ok": False, "error": f"长图超过 10MB（{len(png)} bytes）"}
        try:
            token = self.host._get_tenant_token(app_id, app_secret)
            if not token:
                return {"ok": False, "error": "tenant_access_token 获取失败"}
            image_key = self.host._upload_image(token, png)
            if not image_key:
                return {"ok": False, "error": "im/v1/images 上传失败"}
            res = self.host._feishu_post(
                webhook, secret,
                {"msg_type": "image", "content": {"image_key": image_key}},
            )
            return {
                "ok": bool(res.get("ok")),
                "imageKey": image_key,
                "httpStatus": res.get("httpStatus"),
                "code": res.get("code"),
                "message": res.get("message") or "",
                "raw": (res.get("raw") or "")[:300],
            }
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    # ------------------------------------------------------------------
    # 运行
    # ------------------------------------------------------------------
    def _execute(self, trigger: str, push: bool = True) -> dict:
        started = time.time()
        now = datetime.now()
        payload: dict = {}
        image_bytes: Optional[bytes] = None
        image_note = ""
        image_file = None
        layout = "legacy"
        capture_error = ""
        push_res: dict = {"ok": False, "skipped": True, "note": "未推送"}

        try:
            payload = self.collect()
            # 首选：截取 /digest 移动端速览页（仅用户指定的 5 个模块）
            try:
                from digest_screenshot import capture_mobile_digest
                image_bytes, image_note = capture_mobile_digest(payload)
                layout = "system"
            except Exception as se:
                capture_error = str(se)[:180]
                image_bytes, image_note = self.build_image(payload)
                layout = "legacy"
                if capture_error:
                    image_note = f"{image_note}（系统截图失败，已回退旧版：{capture_error}）"
            if not image_bytes and layout == "system":
                capture_error = "系统截图返回空"
                image_bytes, image_note = self.build_image(payload)
                layout = "legacy"
            if image_bytes:
                os.makedirs(IMAGE_DIR, exist_ok=True)
                image_file = os.path.join(IMAGE_DIR, f"daily_digest_{now.strftime('%Y%m%d_%H%M%S')}.png")
                with open(image_file, "wb") as f:
                    f.write(image_bytes)
                self._prune_images()
            if push:
                if image_bytes:
                    push_res = self.push_image(image_bytes)
                else:
                    push_res = {"ok": False, "error": f"长图生成失败：{image_note}"}
        except Exception as e:
            push_res = {"ok": False, "error": f"执行异常：{str(e)[:200]}"}

        layout_label = "移动端长图" if layout == "system" else "旧版排版"
        if image_bytes and push and push_res.get("ok"):
            msg = f"长图已推送 · {layout_label} · {len(image_bytes)//1024}KB · {image_note}"
            ok = True
        elif image_bytes and not push:
            msg = f"长图已生成（未推送）· {layout_label} · {len(image_bytes)//1024}KB · {image_note}"
            ok = True
        elif image_bytes:
            msg = f"长图已生成（{layout_label}），但推送失败：{push_res.get('error') or push_res.get('message') or 'unknown'}"
            ok = False
        else:
            msg = f"长图生成失败：{image_note or (push_res.get('error') or 'unknown')}"
            ok = False

        entry = {
            "ts": now.strftime("%Y-%m-%d %H:%M:%S"),
            "trigger": trigger,
            "ok": bool(ok),
            "message": msg,
            "layout": layout,
            "tradeDate": payload.get("tradeDate") or now.date().isoformat(),
            "asOf": payload.get("asOf") or {},
            "image": {
                "file": os.path.basename(image_file) if image_file else None,
                "bytes": len(image_bytes) if image_bytes else 0,
                "size": image_note,
                "layout": layout,
                "captureError": capture_error,
            },
            "push": push_res,
            "errors": (payload.get("errors") or [])[:5],
            "elapsedMs": int((time.time() - started) * 1000),
        }
        self._append_log(entry)
        try:
            self.host._log_run("daily_digest", bool(ok), msg, 1 if ok else 0, ts=entry["ts"])
        except Exception:
            pass
        print(f"[每日收盘] {entry['ts']} {trigger}: {'成功' if ok else '失败'} · {msg}")
        return entry

    def run(self, trigger: str = "manual", push: bool = True) -> dict:
        with self._lock:
            if self._running:
                return {"ok": False, "busy": True, "error": "正在生成 / 推送中，请稍候"}
            self._running = True
        try:
            return self._execute(trigger, push)
        finally:
            with self._lock:
                self._running = False

    def run_async(self, trigger: str = "manual", push: bool = True) -> dict:
        with self._lock:
            if self._running:
                return {"ok": False, "busy": True, "error": "正在生成 / 推送中，请稍候"}
            self._running = True

        def _worker():
            try:
                self._execute(trigger, push)
            finally:
                with self._lock:
                    self._running = False

        threading.Thread(target=_worker, name="DailyDigestRun", daemon=True).start()
        return {"ok": True, "started": True, "trigger": trigger}

    # ------------------------------------------------------------------
    # API 路由
    # ------------------------------------------------------------------
    def register_routes(self, app: FastAPI):
        @app.get("/api/daily-digest/status")
        def api_daily_digest_status():
            try:
                return self.status()
            except Exception as e:
                return JSONResponse(status_code=500, content={"ok": False, "error": str(e)[:200]})

        @app.post("/api/daily-digest/config")
        def api_daily_digest_config(payload: dict = Body(default={})):
            try:
                return self.update_config(payload or {})
            except Exception as e:
                return JSONResponse(status_code=500, content={"ok": False, "error": str(e)[:200]})

        @app.post("/api/daily-digest/run")
        def api_daily_digest_run(payload: dict = Body(default={})):
            try:
                push = bool((payload or {}).get("push", True))
                return self.run_async("manual", push=push)
            except Exception as e:
                return JSONResponse(status_code=500, content={"ok": False, "error": str(e)[:200]})

        @app.get("/api/daily-digest/last-image")
        def api_daily_digest_last_image():
            info = self._latest_image()
            if not info:
                return JSONResponse(status_code=404, content={"ok": False, "error": "暂无长图"})
            path = os.path.join(IMAGE_DIR, info["file"])
            if not os.path.exists(path):
                return JSONResponse(status_code=404, content={"ok": False, "error": "长图文件不存在"})
            return FileResponse(path, media_type="image/png", headers={"Cache-Control": "no-store"})
