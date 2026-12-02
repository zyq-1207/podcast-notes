@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Install local transcription components

set "PYEXE="
set "CAND="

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
if not defined PYEXE goto nopython

echo.
echo  Installing local transcription engine (about 300 MB, needs network)
echo  Python: %PYEXE%
echo.
%PYEXE% -m pip install --upgrade --no-warn-script-location --target "%~dp0vendor" faster-whisper
if errorlevel 1 (
  echo.
  echo [ERROR] Install failed. Try a mirror:
  echo   %PYEXE% -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple --target "%~dp0vendor" faster-whisper
  pause
  exit /b 1
)
echo.
echo  Done. The model downloads automatically on first use (small, about 480 MB).
pause
exit /b 0

:check_path
"%CAND%" -c "import sys;sys.exit(0 if sys.version_info>=(3,9) else 1)" >nul 2>nul
if not errorlevel 1 set "PYEXE=%CAND%"
goto :eof

:nopython
echo.
echo [ERROR] No usable Python found. Install Python 3.9+ from https://www.python.org/downloads/
echo         Remember to tick "Add python.exe to PATH" during installation.
pause
exit /b 1
