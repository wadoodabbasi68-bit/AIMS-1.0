@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" call setup.bat
if exist ".venv\Scripts\pythonw.exe" (
  ".venv\Scripts\pythonw.exe" src\aims_orbit_core.py
) else (
  py -3 src\aims_orbit_core.py
)
