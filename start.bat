@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Podcast Notes

set "PYEXE="
if exist "%~dp0python-path.txt" set /p PYEXE=<"%~dp0python-path.txt"
if not defined PYEXE if exist "C:\Users\yuki\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe" set "PYEXE=C:\Users\yuki\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
if not defined PYEXE (
  where python >nul 2>nul && set "PYEXE=python"
)
if not defined PYEXE (
  where py >nul 2>nul && set "PYEXE=py"
)
if not defined PYEXE goto nopython

rem ---- already running and up to date? just open it ----
"%PYEXE%" "%~dp0server.py" --ensure
if not errorlevel 1 goto open

rem ---- start in background (pythonw = no console window) ----
set "PYWEXE=%PYEXE:python.exe=pythonw.exe%"
if not exist "%PYWEXE%" set "PYWEXE=%PYEXE%"

set PODNOTE_NO_OPEN=1
set PODNOTE_DAEMON=1
start "" /D "%~dp0" "%PYWEXE%" "%~dp0server.py"

set /a TRIES=0
:wait
"%PYEXE%" "%~dp0server.py" --probe >nul 2>nul
if not errorlevel 1 goto open
set /a TRIES+=1
if %TRIES% geq 25 goto failed
ping -n 2 127.0.0.1 >nul
goto wait

:open
set "APPURL=http://127.0.0.1:8765/"
for /f "usebackq delims=" %%u in (`"%PYEXE%" "%~dp0server.py" --url`) do set "APPURL=%%u"
start "" "%APPURL%"
exit /b 0

:failed
echo.
echo [ERROR] Server did not start within 25 seconds.
echo.
echo ---- last lines of data\server.log ----
powershell -NoProfile -Command "if (Test-Path '%~dp0data\server.log') { Get-Content '%~dp0data\server.log' -Tail 20 }"
echo ----------------------------------------
echo Write down the message above and send it back for help.
pause
exit /b 1

:nopython
echo.
echo [ERROR] Python not found.
echo Install Python 3.10+, or create python-path.txt with the full path to python.exe
pause
exit /b 1
