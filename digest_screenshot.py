"""
长图截图（无头 Chrome / Edge + CDP）
====================================
1) capture_mobile_digest —— 打开 /digest 移动端速览页，按 1080px 竖版比例整页截图（每日收盘数据）
2) capture_advisor_report —— 打开工作台投顾页，等待扫描完成后导出 9:16 客户版报告 Canvas
   （每日机会推送使用，纯图片、不发送文本卡片）

不引入 Playwright / Selenium，使用 websocket-client 直连 CDP。
截图失败时抛出异常，由调用方决定回退策略。
"""

import base64
import io
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
from typing import List, Optional, Tuple

import requests
import websocket

PAGE_URL = "http://127.0.0.1:8765/digest"
ADVISOR_PAGE_URL = "http://127.0.0.1:8765/"
PAGE_WIDTH = 1080
MAX_IMAGE_HEIGHT = 15000  # 控制单张 PNG 的像素高度，避免浏览器纹理上限

BROWSER_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
]


def _find_browser() -> Optional[str]:
    for path in BROWSER_CANDIDATES:
        if os.path.exists(path):
            return path
    return None


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


class _CDP:
    def __init__(self, ws_url: str):
        self.ws = websocket.create_connection(ws_url, timeout=45, suppress_origin=True)
        self._id = 0

    def send(self, method: str, params: Optional[dict] = None, timeout: float = 60.0) -> dict:
        self._id += 1
        mid = self._id
        self.ws.settimeout(timeout)
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            raw = self.ws.recv()
            if not raw:
                raise RuntimeError(f"CDP {method}: 连接已关闭")
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method}: {msg.get('error')}")
                return msg.get("result") or {}

    def eval(self, expression: str, await_promise: bool = False):
        res = self.send("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": await_promise,
        })
        if res.get("exceptionDetails"):
            raise RuntimeError(f"JS 异常: {str(res.get('exceptionDetails'))[:300]}")
        result = res.get("result") or {}
        return result.get("value")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def _wait(cdp: _CDP, expression: str, timeout: float = 30.0, label: str = "") -> bool:
    end = time.time() + timeout
    last_err = None
    while time.time() < end:
        try:
            if cdp.eval(expression):
                return True
        except Exception as e:
            last_err = e
        time.sleep(0.35)
    raise TimeoutError(f"等待超时：{label or expression}（{last_err or '条件未满足'}）")


def _launch(width: int, height: int):
    browser = _find_browser()
    if not browser:
        raise RuntimeError("未找到本机 Chrome / Edge 可执行文件")
    port = _free_port()
    profile = tempfile.mkdtemp(prefix="quant_digest_chrome_")
    args = [
        browser,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile}",
        "--headless=new",
        "--disable-gpu",
        "--hide-scrollbars",
        "--mute-audio",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
        "--force-color-profile=srgb",
        "--remote-allow-origins=*",
        f"--window-size={width},{height}",
        "about:blank",
    ]
    creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=creation)

    ws_url = None
    deadline = time.time() + 35
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"浏览器提前退出，code={proc.returncode}")
        try:
            r = requests.get(f"http://127.0.0.1:{port}/json/list", timeout=1.5)
            tabs = r.json()
            pages = [t for t in tabs if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
            if pages:
                ws_url = pages[0]["webSocketDebuggerUrl"]
                break
        except Exception:
            pass
        time.sleep(0.4)
    if not ws_url:
        _kill(proc)
        shutil.rmtree(profile, ignore_errors=True)
        raise RuntimeError("无法连接 Chrome 调试端口")
    return proc, profile, ws_url


def _kill(proc):
    if not proc:
        return
    try:
        if proc.poll() is None:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
                )
            else:
                proc.kill()
    except Exception:
        pass


def _downscale_if_needed(data: bytes) -> Tuple[bytes, str]:
    if len(data) <= 9_500_000:
        return data, ""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data)).convert("RGB")
        for _ in range(4):
            if len(data) <= 9_500_000:
                break
            factor = max(0.55, min(0.95, (9_000_000 / float(len(data))) ** 0.5))
            im = im.resize((max(1, int(im.width * factor)), max(1, int(im.height * factor))), Image.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="PNG", optimize=True)
            data = buf.getvalue()
        return data, f" · 已压缩至 {im.width}x{im.height}"
    except Exception:
        return data, ""


def _capture_once(payload: Optional[dict], scale: float) -> Tuple[bytes, str]:
    proc = None
    profile = None
    cdp = None
    try:
        proc, profile, ws_url = _launch(PAGE_WIDTH, 1600)
        cdp = _CDP(ws_url)
        cdp.send("Page.enable")
        cdp.send("Runtime.enable")
        cdp.send("Emulation.setDeviceMetricsOverride", {
            "width": PAGE_WIDTH,
            "height": 1600,
            "deviceScaleFactor": scale,
            "mobile": False,
            "screenWidth": PAGE_WIDTH,
            "screenHeight": 1600,
        })
        cdp.send("Page.navigate", {"url": PAGE_URL})
        time.sleep(0.8)
        _wait(cdp, "document.readyState === 'complete' || document.readyState === 'interactive'", 25, "页面加载")
        _wait(cdp, "window.__DIGEST_READY__ === true", 75, "移动端速览页渲染完成")
        time.sleep(0.6)

        raw = cdp.eval(
            "(() => { const d = document.documentElement; const b = document.body;"
            " return JSON.stringify({ w: Math.max(d.scrollWidth, b.scrollWidth, 1080),"
            " h: Math.max(d.scrollHeight, b.scrollHeight) }); })()"
        )
        dim = json.loads(raw or "{}")
        width = int(dim.get("w") or PAGE_WIDTH)
        height = int(dim.get("h") or 1600)
        if width < 1000:
            width = PAGE_WIDTH
        if height < 1200:
            height = 1200

        # 动态限制输出像素高度，避免超过 Chrome 截图纹理上限
        eff_scale = scale
        if height * eff_scale > MAX_IMAGE_HEIGHT:
            eff_scale = max(1.25, MAX_IMAGE_HEIGHT / float(height))
        if abs(eff_scale - scale) > 0.01:
            cdp.send("Emulation.setDeviceMetricsOverride", {
                "width": PAGE_WIDTH,
                "height": 1600,
                "deviceScaleFactor": eff_scale,
                "mobile": False,
                "screenWidth": PAGE_WIDTH,
                "screenHeight": 1600,
            })
            time.sleep(0.3)

        res = cdp.send("Page.captureScreenshot", {
            "format": "png",
            "fromSurface": True,
            "captureBeyondViewport": True,
            "clip": {
                "x": 0,
                "y": 0,
                "width": width,
                "height": height,
                "scale": 1,
            },
        }, timeout=120)
        data = res.get("data")
        if not data:
            raise RuntimeError("截图为空")
        png = base64.b64decode(data)
        png, compress_note = _downscale_if_needed(png)
        meta = {}
        try:
            meta = json.loads(cdp.eval("JSON.stringify(window.__DIGEST_META__ || {})") or "{}")
        except Exception:
            pass
        note = f"移动端长图 {width}x{height} @{eff_scale:.1f}x{compress_note}"
        errs = meta.get("errors") or []
        if errs:
            note += f" · 页面数据异常 {len(errs)} 项"
        return png, note
    finally:
        if cdp:
            cdp.close()
        _kill(proc)
        if profile:
            shutil.rmtree(profile, ignore_errors=True)


def capture_mobile_digest(payload: Optional[dict] = None, scale: float = 2.0) -> Tuple[bytes, str]:
    """打开 /digest 移动端速览页并整页截图，返回 (png_bytes, note)。失败抛出异常。"""
    last_err: Optional[Exception] = None
    for attempt in range(2):
        try:
            return _capture_once(payload, scale)
        except Exception as e:
            last_err = e
            if attempt == 0:
                time.sleep(1.0)
    raise RuntimeError(f"移动端长图截图失败：{str(last_err)[:200]}")


def capture_advisor_report(symbols: Optional[List[str]] = None, timeout: float = 180.0) -> Tuple[bytes, str]:
    """打开工作台投顾页，等待扫描完成后导出 9:16 客户版报告 Canvas（1080×1920）。

    symbols 为空时由前端默认选中 Top 机会；传入时按推送品种渲染，保证图片与卡片一致。
    返回 (png_bytes, note)，失败抛出异常。
    """
    proc = None
    profile = None
    cdp = None
    try:
        proc, profile, ws_url = _launch(1400, 900)
        cdp = _CDP(ws_url)
        cdp.send("Page.enable")
        cdp.send("Runtime.enable")
        cdp.send("Page.navigate", {"url": ADVISOR_PAGE_URL})
        _wait(cdp, "document.readyState === 'complete' || document.readyState === 'interactive'", 45, "工作台页面加载")
        _wait(cdp, "!!(window.QuantApp && window.QuantApp.AdvisorModule)", 45, "投顾模块加载")
        cdp.eval("(function(){ window.QuantApp.AdvisorModule.setActive(true); return true; })()")
        _wait(cdp, "!!(window.QuantApp.AdvisorModule.getState().data)", timeout, "投顾扫描完成")

        sym_json = json.dumps([str(s).upper() for s in (symbols or []) if s])
        cdp.eval(
            "(function(){ var A = window.QuantApp.AdvisorModule; var st = A.getState();"
            f" var syms = {sym_json};"
            " if (syms.length) { st.selected = new Set(syms); }"
            " A.renderReport(); return true; })()"
        )
        _wait(
            cdp,
            "(() => { try { const c = document.getElementById('advReportCanvas'); if (!c) return false;"
            " return c.getContext('2d').getImageData(2, 2, 1, 1).data[3] > 0; } catch (e) { return false; } })()",
            15,
            "客户版报告绘制完成",
        )
        time.sleep(0.3)

        raw = cdp.eval(
            "(() => { const c = document.getElementById('advReportCanvas');"
            " return JSON.stringify({ w: c.width, h: c.height,"
            " d: c.toDataURL('image/png') }); })()"
        )
        info = json.loads(raw or "{}")
        data_url = str(info.get("d") or "")
        if not data_url.startswith("data:image/png;base64,"):
            raise RuntimeError("未能获取客户版报告 Canvas")
        png = base64.b64decode(data_url.split(",", 1)[1])
        png, compress_note = _downscale_if_needed(png)
        w = int(info.get("w") or 1080)
        h = int(info.get("h") or 1920)
        note = f"投顾长图 {w}x{h}{compress_note}"
        return png, note
    finally:
        if cdp:
            cdp.close()
        _kill(proc)
        if profile:
            shutil.rmtree(profile, ignore_errors=True)


if __name__ == "__main__":
    demo = {"tradeDate": "2026-12-08"}
    png, note = capture_mobile_digest(demo)
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "daily_digest", "_mobile_test.png")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "wb") as f:
        f.write(png)
    print("saved", out, len(png), note)
