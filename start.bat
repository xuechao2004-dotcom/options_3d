@echo off
chcp 936 >nul
cd /d "%~dp0"

echo ========================================================
echo   商品量化工作台 - 真实宏观与交易数据服务
echo ========================================================
echo.

where python >nul 2>nul
if errorlevel 1 (
  echo [错误] 未检测到 Python，请安装 Python 并加入 PATH。
  pause
  exit /b 1
)

echo [0/4] 清理本工作台已有服务端口...
for %%p in (8765 8766 8767) do (
  for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":%%p" ^| findstr "LISTENING"') do (
    taskkill /F /PID %%a /T >nul 2>nul
  )
)
ping -n 3 127.0.0.1 >nul

echo [1/4] 启动资金流向采集服务 8766...
start "FundFlow-8766" /min python flow_bridge.py

echo [2/4] 启动真实宏观与库存服务 8767...
start "Macro-8767" /min python macro_bridge.py

echo [3/4] 工作台将在服务就绪后打开 http://127.0.0.1:8765/ ...
start /min "" python _launch.py

echo [4/4] 启动期权 3D 曲面桥接服务 8765...
echo       前台运行：期权定价 worker 继承本窗口，不额外弹出终端。
python options_bridge.py

echo.
echo [提示] 8765 已退出，8766/8767 可通过 stop.bat 停止。
pause
