@echo off
setlocal
cd /d "%~dp0"
title AC Coach

rem ---- find Python 3.11 or newer ----
set "PY="
call :try py -3
if not defined PY call :try python
if not defined PY call :try "%LOCALAPPDATA%\Programs\Python\Launcher\py.exe" -3
if not defined PY for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if not defined PY call :try "%%D\python.exe"

if not defined PY (
  echo AC Coach needs Python 3.11 or newer, and it isn't installed yet.
  echo.
  where winget >nul 2>&1
  if errorlevel 1 goto manual
  choice /c YN /m "Install Python now (free, from python.org via Windows' winget, about 2 minutes)"
  if errorlevel 2 goto manual
  winget install -e --id Python.Python.3.13 --scope user --accept-package-agreements --accept-source-agreements
  call :try "%LOCALAPPDATA%\Programs\Python\Launcher\py.exe" -3
  if not defined PY for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if not defined PY call :try "%%D\python.exe"
  if not defined PY (
    echo.
    echo Python was installed. Close this window and double-click "Start AC Coach" again.
    pause
    exit /b 1
  )
)

rem ---- the window needs Tk, which the python.org installer includes ----
%PY% -c "import tkinter" >nul 2>&1
if errorlevel 1 (
  echo Your Python is missing "tcl/tk and IDLE". Re-run the Python installer, choose Modify,
  echo tick "tcl/tk and IDLE", then start AC Coach again.
  pause
  exit /b 1
)

rem ---- start the window without a console ----
%PY% "%~dp0accoach\launch.py" %*
exit /b 0

:try
%* -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if not errorlevel 1 set "PY=%*"
exit /b 0

:manual
echo Install Python 3.11 or newer from https://www.python.org/downloads/
echo During setup, tick "Add python.exe to PATH". Then double-click "Start AC Coach" again.
start "" https://www.python.org/downloads/
pause
exit /b 1
