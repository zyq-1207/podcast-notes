@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Podcast Notes

rem ------------------------------------------------------------------
rem  1. find a REAL python (the Windows Store alias does not count)
rem ------------------------------------------------------------------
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

rem ------------------------------------------------------------------
rem  2. windowless interpreter so the console can go away
rem ------------------------------------------------------------------
set "PYWEXE=%PYEXE%"
call :derive_pyw

rem ------------------------------------------------------------------
rem  3. already running and up to date? just open it
rem ------------------------------------------------------------------
%PYEXE% "%~dp0server.py" --ensure >nul 2>nul
if not errorlevel 1 goto open

rem ------------------------------------------------------------------
rem  4. start in background
rem ------------------------------------------------------------------
start "" /D "%~dp0" %PYWEXE% "%~dp0server.py"

set /a TRIES=0
:wait
%PYEXE% "%~dp0server.py" --probe >nul 2>nul
if not errorlevel 1 goto open
set /a TRIES+=1
if %TRIES% geq 25 goto failed
ping -n 2 127.0.0.1 >nul
goto wait

:open
set "APPURL=http://127.0.0.1:8765/"
for /f "usebackq delims=" %%u in (`%PYEXE% "%~dp0server.py" --url`) do set "APPURL=%%u"
start "" "%APPURL%"
exit /b 0

:failed
echo.
echo [ERROR] The server did not start within 25 seconds.
echo.
echo ---- last lines of data\server.log ----
powershell -NoProfile -Command "if (Test-Path '%~dp0data\server.log') { Get-Content '%~dp0data\server.log' -Tail 20 } else { 'no log file' }"
echo ----------------------------------------
echo Copy the lines above when asking for help.
pause
exit /b 1

:nopython
if exist "%~dp0messages\nopython.txt" (
  type "%~dp0messages\nopython.txt"
) else (
  echo [!] No usable Python found. Install Python 3.9+ from https://www.python.org/downloads/
  echo Remember to tick "Add python.exe to PATH" during installation.
)
echo.
pause >nul
start "" "https://www.python.org/downloads/"
exit /b 1

rem --- helpers -------------------------------------------------------
:check_path
"%CAND%" -c "import sys;sys.exit(0 if sys.version_info>=(3,9) else 1)" >nul 2>nul
if not errorlevel 1 set "PYEXE=%CAND%"
goto :eof

:derive_pyw
echo %PYEXE% | findstr /i /c:"python.exe" >nul
if errorlevel 1 goto :eof
set "PYWEXE=%PYEXE:python.exe=pythonw.exe%"
if exist "%PYWEXE%" goto :eof
set "PYWEXE=%PYEXE%"
goto :eof
