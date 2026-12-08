# -*- coding: utf-8 -*-
"""运维告警通道：复用飞书 Webhook + 2 小时冷却去重 + 服务连续失联计数。

设计原则：
- 告警失败不得影响主流程（所有异常在内部捕获并写 logs/ops_alert.log）。
- 同一 kind+标题+正文 2 小时内只发送一次；可用 force=True 绕过。
- Webhook / secret 只从本机 feishu_config.json 读取，不写入前端。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))
MAINT_DIR = BASE_DIR / "maintenance"
if str(MAINT_DIR) not in sys.path:
    sys.path.insert(0, str(MAINT_DIR))

try:
    from safe_io import atomic_save_json  # type: ignore
except Exception:  # pragma: no cover
    atomic_save_json = None

CONFIG_PATH = BASE_DIR / "feishu_config.json"
LOG_DIR = BASE_DIR / "logs"
COOLDOWN_PATH = LOG_DIR / "ops_alert_cooldown.json"
SERVICE_STATE_PATH = LOG_DIR / "service_health_state.json"
ALERT_LOG = LOG_DIR / "ops_alert.log"
FEISHU_BOT_HOSTS = ("open.feishu.cn", "open.larksuite.com")
DEFAULT_COOLDOWN_SEC = 7200


def _atomic_write(path: Path, payload: dict) -> bool:
    try:
        if atomic_save_json is not None and atomic_save_json(path, payload):
            return True
    except Exception:
        pass
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def _read_json(path: Path) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _log(text: str) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(ALERT_LOG, "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {text}\n")
    except Exception:
        pass


def _is_feishu_url(url: str) -> bool:
    try:
        if not url.startswith("https://"):
            return False
        host = url.split("://", 1)[1].split("/", 1)[0].lower()
        return any(host == h or host.endswith("." + h) for h in FEISHU_BOT_HOSTS)
    except Exception:
        return False


def _sign(secret: str) -> Tuple[str, str]:
    ts = str(int(time.time()))
    string_to_sign = f"{ts}\n{secret}"
    digest = hmac.new(string_to_sign.encode("utf-8"), b"", hashlib.sha256).digest()
    return ts, base64.b64encode(digest).decode("utf-8")


def send_ops_alert(
    kind: str,
    title: str,
    message: str,
    *,
    force: bool = False,
    cooldown_sec: int = DEFAULT_COOLDOWN_SEC,
) -> Dict[str, Any]:
    """发送一条飞书运维告警；返回明确状态，不抛异常。"""
    cfg = _read_json(CONFIG_PATH)
    if not cfg.get("enabled", True):
        _log(f"skip kind={kind} reason=feishu_disabled")
        return {"ok": False, "skipped": True, "error": "feishu_disabled"}

    webhook = str(cfg.get("webhook") or "").strip()
    if not webhook:
        _log(f"skip kind={kind} reason=webhook_missing")
        return {"ok": False, "skipped": True, "error": "webhook_missing"}
    if not _is_feishu_url(webhook):
        _log(f"skip kind={kind} reason=webhook_domain_invalid")
        return {"ok": False, "skipped": True, "error": "webhook_domain_invalid"}

    key = hashlib.sha1(f"{kind}|{title}|{message}".encode("utf-8")).hexdigest()
    now = time.time()
    cooldown = _read_json(COOLDOWN_PATH)
    last = float(cooldown.get(key) or 0.0)
    if not force and now - last < cooldown_sec:
        remain = int(cooldown_sec - (now - last))
        _log(f"dedupe kind={kind} key={key[:10]} remain={remain}s")
        return {"ok": False, "skipped": True, "error": "cooldown", "remainSec": remain}

    text = (
        "【QUANT Pro 运维告警】\n"
        f"类型：{kind}\n"
        f"标题：{title}\n"
        f"时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"详情：{message[:1800]}"
    )
    payload: Dict[str, Any] = {"msg_type": "text", "content": {"text": text}}
    secret = str(cfg.get("secret") or "").strip()
    if secret:
        ts, sign = _sign(secret)
        payload["timestamp"] = ts
        payload["sign"] = sign

    try:
        import requests  # 延迟导入，保持模块可被无依赖环境引用

        sess = requests.Session()
        sess.trust_env = False
        resp = sess.post(webhook, json=payload, timeout=12)
        try:
            body = resp.json()
        except ValueError:
            body = {"raw": resp.text[:300]}
        code = body.get("code", body.get("StatusCode"))
        ok = resp.status_code == 200 and (code in (0, None))
        if ok:
            cooldown[key] = now
            # 只保留最近 500 条，避免文件无限增长
            if len(cooldown) > 500:
                for k in sorted(cooldown, key=lambda x: float(cooldown.get(x) or 0))[:100]:
                    cooldown.pop(k, None)
            _atomic_write(COOLDOWN_PATH, cooldown)
        _log(f"send kind={kind} ok={ok} http={resp.status_code} code={code} msg={body.get('msg')}")
        return {
            "ok": bool(ok),
            "httpStatus": resp.status_code,
            "code": code,
            "message": body.get("msg") or body.get("StatusMessage"),
        }
    except Exception as exc:
        _log(f"send kind={kind} error={type(exc).__name__}: {exc}")
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


# ---------------------------------------------------------------------------
# 服务连续失联计数
# ---------------------------------------------------------------------------

def note_service_result(service: str, ok: bool, detail: str = "") -> int:
    """记录一次服务探活结果，返回连续失败次数。"""
    state = _read_json(SERVICE_STATE_PATH)
    services = state.setdefault("services", {})
    item = services.setdefault(str(service), {
        "consecutiveFailures": 0,
        "lastOk": None,
        "lastFailure": None,
    })
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if ok:
        item["consecutiveFailures"] = 0
        item["lastOk"] = now
        item["lastError"] = None
    else:
        item["consecutiveFailures"] = int(item.get("consecutiveFailures") or 0) + 1
        item["lastFailure"] = now
        item["lastError"] = (detail or "")[:300]
    state["updatedAt"] = now
    _atomic_write(SERVICE_STATE_PATH, state)
    return int(item["consecutiveFailures"])


def maybe_alert_service(service: str, ok: bool, detail: str = "", threshold: int = 3) -> Dict[str, Any]:
    """连续失联达到 threshold 时发送告警（冷却去重由 send_ops_alert 负责）。"""
    count = note_service_result(service, ok, detail)
    if ok or count < threshold:
        return {"alerted": False, "consecutiveFailures": count}
    res = send_ops_alert(
        "service_offline",
        f"{service} 连续 {count} 次探活失败",
        f"最近错误：{detail or 'unknown'}\n阈值：连续 {threshold} 次",
    )
    return {"alerted": bool(res.get("ok")), "consecutiveFailures": count, "send": res}


def service_health_state() -> dict:
    return _read_json(SERVICE_STATE_PATH)


def exchange_not_ready_alert(pending: Dict[str, str], trade_date: str) -> Dict[str, Any]:
    detail = "\n".join(f"- {ex}: {msg}" for ex, msg in sorted(pending.items()))
    return send_ops_alert(
        "exchange_pending_eod",
        f"{trade_date} 仍有 {len(pending)} 家交易所未就绪",
        detail or "无明细",
    )


def schema_drift_alert(exchange: str, trade_date: str, error: str) -> Dict[str, Any]:
    return send_ops_alert(
        "schema_drift",
        f"{exchange} {trade_date} 行情表头/Schema 漂移",
        error,
    )


def service_offline_alert(service: str, count: int, detail: str) -> Dict[str, Any]:
    return send_ops_alert(
        "service_offline",
        f"{service} 连续 {count} 次探活失败",
        detail,
    )
