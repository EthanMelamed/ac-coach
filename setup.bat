@echo off
rem One-time setup: installs the natural voice, downloads it, then checks everything.
cd /d "%~dp0"
py -3 --version >nul 2>&1
if %errorlevel%==0 (set "PY=py -3") else (set "PY=python")
echo Installing the natural voice engine (Piper)...
%PY% -m pip install --upgrade piper-tts
echo.
echo Downloading the voice...
%PY% coach.py --get-voice
echo.
%PY% coach.py --check
pause
