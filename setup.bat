@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Install local transcription components

set "PYEXE="
if exist "%~dp0python-path.txt" set /p PYEXE=<"%~dp0python-path.txt"
if not defined PYEXE if exist "C:\Users\yuki\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe" set "PYEXE=C:\Users\yuki\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
if not defined PYEXE (
  where python >nul 2>nul && set "PYEXE=python"
)
if not defined PYEXE goto nopython

echo Installing faster-whisper into vendor\ (about 300 MB, needs network) ...
"%PYEXE%" -m pip install --upgrade --no-warn-script-location --target "%~dp0vendor" faster-whisper
if errorlevel 1 (
  echo.
  echo [ERROR] Install failed. Try the Tsinghua mirror:
  echo   "%PYEXE%" -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple --target "%~dp0vendor" faster-whisper
  pause
  exit /b 1
)
echo.
echo Done. Models tiny/base/small are already in data\models\.
pause
exit /b 0

:nopython
echo.
echo [ERROR] Python not found. Install Python 3.10+ and run again.
pause
exit /b 1
