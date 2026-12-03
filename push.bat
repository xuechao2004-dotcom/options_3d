@echo off
chcp 65001 >nul
cd /d "%~dp0"
git add .
git commit -m "update workbench %date% %time%"
git push
echo.
echo [完成] 最新版本已同步至 GitHub！
pause