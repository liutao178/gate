# Gate AI Trader external watchdog — register via Task Scheduler every 1 min.
# Checks heartbeat file; restarts backend if stale > 60s.

$ErrorActionPreference = "Stop"
$AppData = Join-Path $env:LOCALAPPDATA "gate-ai-trader"
$Heartbeat = Join-Path $AppData "watchdog.heartbeat"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$BackendScript = Join-Path $Root "start-backend.ps1"
$StaleMs = 60000

function Write-Log($msg) {
  $line = "{0:u} {1}" -f (Get-Date).ToUniversalTime(), $msg
  $log = Join-Path $AppData "watchdog.log"
  New-Item -ItemType Directory -Force -Path $AppData | Out-Null
  Add-Content -Path $log -Value $line
}

if (-not (Test-Path $Heartbeat)) {
  Write-Log "heartbeat missing — starting backend"
  Start-Process powershell -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $BackendScript -WindowStyle Hidden
  exit 0
}

try {
  $ts = [int64](Get-Content $Heartbeat -Raw).Trim()
} catch {
  Write-Log "heartbeat unreadable — restart"
  Start-Process powershell -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $BackendScript -WindowStyle Hidden
  exit 0
}

$now = [int64]([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds())
$age = $now - $ts
if ($age -gt $StaleMs) {
  Write-Log "heartbeat stale ${age}ms — restarting backend"
  Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" |
    Where-Object { $_.CommandLine -match 'app\.main|uvicorn.*app\.main' } |
    ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force } catch {} }
  Start-Sleep -Seconds 2
  Start-Process powershell -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $BackendScript -WindowStyle Hidden
} else {
  Write-Log "ok age=${age}ms"
}
