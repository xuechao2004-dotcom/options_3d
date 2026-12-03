@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ========================================================
echo   商品量化工作台 · 纯本地极速双启 (v6.0 / v3.0)
echo ========================================================
echo.

where python >nul 2>nul
if errorlevel 1 (
echo [错误] 未检测到 Python，请确认已安装 Python 并加入 PATH。
pause
exit /b 1
)

echo [1/3] 正在后台启动全市场资金流向采集服务 (端口 8766)...
start "FundFlow-Bridge-8766" /min python flow_bridge.py

echo [2/3] 3 秒后自动在浏览器打开工作台 http://127.0.0.1:8765/ ...
start /min "" cmd /c "timeout /t 3 /nobreak >nul & start http://127.0.0.1:8765/"

echo [3/3] 正在启动商品期权 3D 曲面桥接服务 (端口 8765)...
python options_bridge.py

echo.
echo [提示] 8765 期权服务已退出。
pause