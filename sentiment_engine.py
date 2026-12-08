import math
import time

# 资金行为四象限权重：增仓上涨主动多头进攻 +1；增仓下跌主动空头打压 -1
BEHAVIOR_WEIGHTS = {
    "多增": 1.00,
    "空平": 0.45,
    "持平": 0.00,
    "多平": -0.45,
    "空增": -1.00,
}

QUADRANT_KEYS = {
    "多增": "long_add",
    "空增": "short_add",
    "空平": "short_cover",
    "多平": "long_cover",
}


class MarketSentimentEngine:
    """全市场商品情绪指数（0-100，50 中性）

    三因子融合：
    - 资金加权涨跌动量 40%
    - 四象限资金行为 35%
    - 市场广度与增仓共振 25%
    """

    def __init__(self):
        # 盘中序列由 flow_bridge 的持久化采样器统一维护，本类仅做纯计算，避免内存序列重启即丢失
        pass

    @staticmethod
    def _cap_weights(symbols: list, cap: float = 0.12) -> dict:
        raw = {s["symbol"]: max(0.01, float(s.get("totalCapYi") or 0.01)) for s in symbols}
        total = sum(raw.values()) or 1.0
        w = {k: v / total for k, v in raw.items()}
        # 迭代封顶并重归一化，防止黄金/铜/原油单品种绑架全市场指数
        for _ in range(4):
            excess = 0.0
            free_keys = []
            for k, val in w.items():
                if val > cap:
                    excess += val - cap
                    w[k] = cap
                else:
                    free_keys.append(k)
            if excess <= 1e-6 or not free_keys:
                break
            free_sum = sum(w[k] for k in free_keys) or 1.0
            for k in free_keys:
                w[k] += excess * (w[k] / free_sum)
        return w

    @staticmethod
    def _classify_regime(score: float) -> str:
        if score >= 80:
            return "极度亢奋"
        if score >= 62:
            return "偏多进攻"
        if score >= 38:
            return "震荡分歧"
        if score >= 20:
            return "偏空防守"
        return "极度恐慌"

    def compute(self, flow_payload: dict) -> dict:
        symbols = flow_payload.get("symbols") or []
        if not symbols:
            return {"ready": False, "score": 50.0, "regime": "无数据"}

        weights = self._cap_weights(symbols, cap=0.12)

        weighted_chg = 0.0
        up_cnt = down_cnt = flat_cnt = 0
        long_add_cnt = short_add_cnt = 0
        long_add_flow = short_add_flow = total_abs_flow = 0.0
        behavior_net = 0.0

        quadrants = {
            "long_add": {"label": "增仓上涨 (多增)", "count": 0, "flowYi": 0.0, "capSharePct": 0.0, "items": []},
            "short_add": {"label": "增仓下跌 (空增)", "count": 0, "flowYi": 0.0, "capSharePct": 0.0, "items": []},
            "short_cover": {"label": "减仓上涨 (空平)", "count": 0, "flowYi": 0.0, "capSharePct": 0.0, "items": []},
            "long_cover": {"label": "减仓下跌 (多平)", "count": 0, "flowYi": 0.0, "capSharePct": 0.0, "items": []},
        }

        sector_acc = {}

        for s in symbols:
            sym = s["symbol"]
            w = weights.get(sym, 0.0)
            chg = float(s.get("chgPct") or 0.0)
            doi = float(s.get("dayDeltaOi") or 0.0)
            net_flow = float(s.get("netFlowYi") or 0.0)
            nature = s.get("nature") or (
                "多增" if (doi > 0 and chg >= 0) else
                "空增" if (doi > 0 and chg < 0) else
                "空平" if (doi < 0 and chg >= 0) else
                "多平" if (doi < 0 and chg < 0) else "持平"
            )

            clipped_chg = max(-8.0, min(8.0, chg))
            weighted_chg += w * clipped_chg

            if chg > 0.05:
                up_cnt += 1
            elif chg < -0.05:
                down_cnt += 1
            else:
                flat_cnt += 1

            bw = BEHAVIOR_WEIGHTS.get(nature, 0.0)
            behavior_net += w * bw

            abs_f = abs(net_flow)
            total_abs_flow += abs_f
            if nature == "多增":
                long_add_cnt += 1
                long_add_flow += abs_f
            elif nature == "空增":
                short_add_cnt += 1
                short_add_flow += abs_f

            qkey = QUADRANT_KEYS.get(nature)
            if qkey:
                q = quadrants[qkey]
                q["count"] += 1
                q["flowYi"] += net_flow
                q["capSharePct"] += w * 100.0
                q["items"].append({
                    "symbol": sym,
                    "name": s.get("name", sym),
                    "sector": s.get("sector", ""),
                    "chgPct": round(chg, 2),
                    "dayDeltaOi": int(doi),
                    "netFlowYi": round(net_flow, 3),
                    "totalCapYi": round(float(s.get("totalCapYi") or 0.0), 2),
                })

            sec = s.get("sector", "其他")
            sa = sector_acc.setdefault(sec, {"wSum": 0.0, "wChg": 0.0, "wBehav": 0.0, "longAdd": 0, "shortAdd": 0, "cnt": 0})
            sa["wSum"] += w
            sa["wChg"] += w * clipped_chg
            sa["wBehav"] += w * bw
            sa["cnt"] += 1
            if nature == "多增":
                sa["longAdd"] += 1
            elif nature == "空增":
                sa["shortAdd"] += 1

        for q in quadrants.values():
            q["flowYi"] = round(q["flowYi"], 2)
            q["capSharePct"] = round(q["capSharePct"], 1)
            q["items"].sort(key=lambda x: abs(x["netFlowYi"]), reverse=True)
            q["items"] = q["items"][:12]

        s_price = 50.0 + 50.0 * math.tanh(weighted_chg / 1.5)
        flow_polarity = (long_add_flow - short_add_flow) / (total_abs_flow + 1e-6)
        s_behavior = 50.0 + 50.0 * max(-1.0, min(1.0, 0.60 * behavior_net + 0.40 * flow_polarity))

        n_total = max(1, len(symbols))
        up_ratio = up_cnt / n_total
        oi_bull_ratio = (long_add_cnt / (long_add_cnt + short_add_cnt)) if (long_add_cnt + short_add_cnt) > 0 else 0.5
        s_breadth = 100.0 * (0.50 * up_ratio + 0.50 * oi_bull_ratio)

        score = max(0.0, min(100.0, 0.40 * s_price + 0.35 * s_behavior + 0.25 * s_breadth))

        sector_sentiments = []
        for sec, sa in sector_acc.items():
            ws = sa["wSum"] or 1e-6
            sec_chg = sa["wChg"] / ws
            sec_behav = sa["wBehav"] / ws
            sec_score = max(0.0, min(100.0, 50.0 + 30.0 * math.tanh(sec_chg / 1.5) + 20.0 * sec_behav))
            sector_sentiments.append({
                "sector": sec,
                "score": round(sec_score, 1),
                "weightedChgPct": round(sec_chg, 2),
                "longAdd": sa["longAdd"],
                "shortAdd": sa["shortAdd"],
                "count": sa["cnt"],
            })
        sector_sentiments.sort(key=lambda x: x["score"], reverse=True)

        ts_clock = flow_payload.get("lastPollTime") or time.strftime("%H:%M:%S")

        return {
            "ready": True,
            "timestamp": ts_clock,
            "score": round(score, 1),
            "regime": self._classify_regime(score),
            "weightedChgPct": round(weighted_chg, 2),
            "upCount": up_cnt,
            "downCount": down_cnt,
            "flatCount": flat_cnt,
            "subScores": {
                "priceMomentum": round(s_price, 1),
                "capitalBehavior": round(s_behavior, 1),
                "marketBreadth": round(s_breadth, 1),
            },
            "quadrants": quadrants,
            "sectors": sector_sentiments,
        }
