@echo off
cd /d "%~dp0"
call _find_python.bat || exit /b
echo Starting paper trader. Dashboard: http://localhost:8765
echo Leave this window open. Close it (or Ctrl+C) to stop - data is saved.
echo.
start "" http://localhost:8765
%PY% kalshi_paper.py
pause
