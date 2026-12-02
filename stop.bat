@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Stop Podcast Notes

set "PYEXE="
if exist "%~dp0python-path.txt" set /p PYEXE=<"%~dp0python-path.txt"
if not defined PYEXE if exist "C:\Users\yuki\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe" set "PYEXE=C:\Users\yuki\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
if not defined PYEXE (
  where python >nul 2>nul && set "PYEXE=python"
)
if not defined PYEXE (
  echo [ERROR] Python not found.
  pause
  exit /b 1
)

"%PYEXE%" "%~dp0server.py" --stop
echo.
pause
