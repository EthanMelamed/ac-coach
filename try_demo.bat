@echo off
cd /d "%~dp0"
py -3 --version >nul 2>&1
if %errorlevel%==0 (py -3 coach.py --sim --laps 3) else (python coach.py --sim --laps 3)
pause
