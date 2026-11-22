@echo off
cd /d "%~dp0"
set "PYTHONHOME="
set "PYTHONPATH="
set "PYTHONNOUSERSITE=1"
set "PYTHONUTF8=1"
"%~dp0runtime\python.exe" "%~dp0app.py"
if errorlevel 1 pause
