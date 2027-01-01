@echo off
cd /d "%~dp0"
call _find_python.bat || exit /b
echo Running backtest on the last 14 days of Kalshi BTC 15-min markets...
echo (first run downloads data - a few minutes)
echo.
%PY% kalshi_backtest.py --days 14
echo.
pause
