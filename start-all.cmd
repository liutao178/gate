@echo off
REM ============================================================================
REM  Windows 10 / 11 friendly launcher for start-all.ps1
REM
REM  Why this file exists: on a default Windows client, the execution policy is
REM  "Restricted", so double-clicking start-all.ps1 or typing .\start-all.ps1
REM  fails with "cannot be loaded because running scripts is disabled".
REM  -ExecutionPolicy Bypass applies to this one process only; it does not change
REM  any machine-wide setting.
REM
REM  Usage:  start-all.cmd
REM          start-all.cmd -NoGold
REM          start-all.cmd -SkipInstall
REM          start-all.cmd -Force
REM          start-all.cmd -ShowWindows
REM ============================================================================

setlocal
set "SCRIPT=%~dp0start-all.ps1"

if not exist "%SCRIPT%" (
  echo [error] start-all.ps1 not found next to this file: %SCRIPT%
  exit /b 1
)

powershell.exe -NoProfile -NoLogo -ExecutionPolicy Bypass -File "%SCRIPT%" %*
set "EXITCODE=%ERRORLEVEL%"

REM Keep the window open when double-clicked, so an error stays readable.
if "%~1"=="" if not "%EXITCODE%"=="0" (
  echo.
  echo [exit code %EXITCODE%] press any key to close...
  pause >nul
)

exit /b %EXITCODE%
