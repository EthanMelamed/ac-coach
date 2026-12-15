@echo off
cd /d "%~dp0"
py -3 --version >nul 2>&1
if %errorlevel%==0 (py -3 coach.py ) else (python coach.py )
pause
