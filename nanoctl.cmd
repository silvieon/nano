@echo off
rem nanoctl: set up, run and use Nano (see tools\scripts\nanoctl.py).
setlocal
set "HERE=%~dp0"
if exist "%HERE%.venv\Scripts\python.exe" (set "PY=%HERE%.venv\Scripts\python.exe") else (set "PY=python")
"%PY%" "%HERE%tools\scripts\nanoctl.py" %*
exit /b %ERRORLEVEL%
