@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Podcast Notes - one click setup

if exist "%~dp0messages\install-intro.txt" type "%~dp0messages\install-intro.txt"

rem ---------- 1. already have a usable python? ----------
set "PYEXE="
call :find_python
if defined PYEXE goto ready

rem ---------- 2. try winget ----------
echo   No Python found. Installing it with winget (about 30 MB) ...
echo.
where winget >nul 2>nul
if errorlevel 1 goto manual

winget install --id Python.Python.3.12 -e --silent --accept-source-agreements --accept-package-agreements
if errorlevel 1 goto manual

for /d %%d in ("%LOCALAPPDATA%\Programs\Python\Python3*") do set "PATH=%PATH%;%%d;%%d\Scripts"
set "PATH=%PATH%;%LOCALAPPDATA%\Programs\Python\Launcher"
set "PYEXE="
call :find_python
if not defined PYEXE goto manual

:ready
if exist "%~dp0messages\ready.txt" type "%~dp0messages\ready.txt"
start "" /D "%~dp0" cmd /c "%~dp0start.bat"
exit /b 0

:manual
if exist "%~dp0messages\nopython.txt" type "%~dp0messages\nopython.txt"
pause >nul
start "" "https://www.python.org/downloads/"
exit /b 1

rem ---------- helpers ----------
:find_python
if exist "%~dp0python-path.txt" (
  set /p CAND=<"%~dp0python-path.txt"
  call :check_path
)
if not defined PYEXE (
  for /f "delims=" %%p in ('where python 2^>nul ^| findstr /v /i "WindowsApps"') do (
    if not defined PYEXE (
      set "CAND=%%p"
      call :check_path
    )
  )
)
if not defined PYEXE (
  where py >nul 2>nul && (
    py -3 -c "import sys;sys.exit(0 if sys.version_info>=(3,9) else 1)" >nul 2>nul
    if not errorlevel 1 set "PYEXE=py -3"
  )
)
goto :eof

:check_path
"%CAND%" -c "import sys;sys.exit(0 if sys.version_info>=(3,9) else 1)" >nul 2>nul
if not errorlevel 1 set "PYEXE=%CAND%"
goto :eof
