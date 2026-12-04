@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

where git >nul 2>nul
if errorlevel 1 (
  echo [ERROR] git not found. Install Git for Windows and add it to PATH.
  pause
  exit /b 1
)

git config --local user.name >nul 2>nul
if errorlevel 1 git config --local user.name "xuechao2004-dotcom"
git config --local user.email >nul 2>nul
if errorlevel 1 git config --local user.email "xuechao2004@gmail.com"

git add -A
if errorlevel 1 (
  echo [ERROR] git add failed.
  pause
  exit /b 1
)

git diff --cached --quiet
if errorlevel 1 (
  git commit -m "update workbench %date% %time%"
  if errorlevel 1 (
    echo [ERROR] commit failed. See output above.
    pause
    exit /b 1
  )
) else (
  echo [INFO] nothing to commit
)

git push
if errorlevel 1 (
  echo [ERROR] push failed. Check network or GitHub login.
  pause
  exit /b 1
)

echo.
echo [DONE] synced to GitHub
pause
