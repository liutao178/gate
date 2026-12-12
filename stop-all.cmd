@echo off
REM ============================================================================
REM  Windows 10 / 11 friendly wrapper for stop-all.ps1
REM
REM  Same reason as start-all.cmd: on a default Windows client the execution
REM  policy is "Restricted", so double-clicking stop-all.ps1 (or typing
REM  .\stop-all.ps1) fails with "cannot be loaded because running scripts is
REM  disabled". -ExecutionPolicy Bypass applies to this one process only and does
REM  not change any machine-wide setting.
REM
REM  Usage:  stop-all.cmd
REM          stop-all.cmd <any args>   (forwarded to stop-all.ps1)
REM
REM  Keep this file pure ASCII: cmd.exe reads it with the OEM code page (GBK on
REM  Chinese Windows) and mangles non-ASCII bytes.
REM ============================================================================

setlocal
set "SCRIPT=%~dp0stop-all.ps1"

if not exist "%SCRIPT%" (
  echo [error] stop-all.ps1 not found next to this file: %SCRIPT%
  exit /b 1
)

powershell.exe -NoProfile -NoLogo -ExecutionPolicy Bypass -File "%SCRIPT%" %*
set "EXITCODE=%ERRORLEVEL%"

REM When double-clicked, keep the window open so the port summary stays readable.
REM %cmdcmdline% starts with "cmd /c" only for Explorer launches; a terminal run
REM has the full path of cmd.exe, so interactive use is not blocked.
if /i "%cmdcmdline:~0,7%"=="cmd /c" (
  echo.
  echo [exit code %EXITCODE%] press any key to close...
  pause >nul
)

exit /b %EXITCODE%
