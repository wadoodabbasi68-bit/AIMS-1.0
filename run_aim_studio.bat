@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
  ".venv\Scripts\pythonw.exe" src\aim_assist_studio.py
) else (
  py -3 src\aim_assist_studio.py
)
if errorlevel 1 pause
