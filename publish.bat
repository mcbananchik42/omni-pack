@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1

where python >nul 2>nul
if errorlevel 1 (
  echo Python not found. Install Python 3.10+ and add it to PATH.
  pause
  exit /b 1
)

python publish.py %*
echo.
pause
