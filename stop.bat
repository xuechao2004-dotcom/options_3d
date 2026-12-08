@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ����ֹͣ��Ʒ��������̨���з��� (8765/8766/8767)...
for %%p in (8765 8766 8767) do (
  for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":%%p" ^| findstr "LISTENING"') do (
    taskkill /F /PID %%a /T >nul 2>nul
  )
)
echo ��ȫ��ֹͣ��
ping -n 4 127.0.0.1 >nul

