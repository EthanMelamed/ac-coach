@echo off
cd /d "%~dp0"
py -3 --version >nul 2>&1
if %errorlevel%==0 (py -3 coach.py --check) else (python coach.py --check)
pause
