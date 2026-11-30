@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
  start "" /B ".venv\Scripts\pythonw.exe" "bridge_service.py"
) else (
  start "" /B pythonw "bridge_service.py"
)
