@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  py -3 -m venv .venv
  if errorlevel 1 (
    echo Failed to create the Python virtual environment. Install Python 3.10+ first.
    pause
    exit /b 1
  )
)
".venv\Scripts\python.exe" src\aims_orbit_core.py --self-test
if errorlevel 1 (
  echo Dump validation failed. See the output above.
  pause
  exit /b 1
)
echo.
echo Setup complete. Build the AIMS Game Runtime driver from an x64 Developer PowerShell with WDK:
echo   .\build_game_runtime.ps1 -Configuration Release -Platform x64
echo Load AimsOrbitGameRuntime.sys with your existing mapper, then run run_aim_studio.bat.
pause
