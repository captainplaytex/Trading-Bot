@echo off
rem Finds a Python that actually works (skips broken or half-finished installs).
set PY=
for %%c in (py python) do if not defined PY %%c -c "import encodings" >nul 2>&1 && set PY=%%c
if not defined PY for /d %%d in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if not defined PY "%%d\python.exe" -c "import encodings" >nul 2>&1 && set PY="%%d\python.exe"
if not defined PY for /d %%d in ("%ProgramFiles%\Python3*") do if not defined PY "%%d\python.exe" -c "import encodings" >nul 2>&1 && set PY="%%d\python.exe"
if not defined PY for /d %%d in ("%LOCALAPPDATA%\Python\pythoncore-3*") do if not defined PY "%%d\python.exe" -c "import encodings" >nul 2>&1 && set PY="%%d\python.exe"
if not defined PY (
  echo.
  echo No working Python found on this computer.
  echo Opening python.org. Use the "standalone installer" link, and CHECK
  echo "Add python.exe to PATH" on the first screen. Then run this file again.
  start https://www.python.org/downloads/windows/
  echo.
  pause
  exit /b 1
)
echo Using Python: %PY%
exit /b 0
