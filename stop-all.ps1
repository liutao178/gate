# Stop Gate / Gold / Frontend listeners started by start-all.ps1
# Usage: .\stop-all.ps1

$ErrorActionPreference = "Continue"
$Root = $PSScriptRoot
$PidFile = Join-Path $Root ".run\pids.json"

function Stop-PortListeners([int]$Port) {
  $pids = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
    Select-Object -ExpandProperty OwningProcess -Unique
  foreach ($procId in $pids) {
    if ($procId -and $procId -ne 0) {
      try {
        $p = Get-Process -Id $procId -ErrorAction Stop
        Write-Host "  stop :$Port PID $procId ($($p.ProcessName))" -ForegroundColor DarkYellow
        Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
      } catch {
        Write-Host "  :$Port PID $procId already gone" -ForegroundColor DarkGray
      }
    }
  }
}

Write-Host "==> Stopping services..." -ForegroundColor Cyan

if (Test-Path $PidFile) {
  try {
    $records = Get-Content $PidFile -Raw | ConvertFrom-Json
    if ($records -isnot [System.Array]) { $records = @($records) }
    foreach ($rec in $records) {
      if ($rec.pid) {
        Stop-Process -Id ([int]$rec.pid) -Force -ErrorAction SilentlyContinue
        Write-Host "  stopped recorded PID $($rec.pid) ($($rec.name))" -ForegroundColor DarkYellow
      }
    }
  } catch {
    Write-Host "  (pids.json unreadable, falling back to ports)" -ForegroundColor DarkGray
  }
  Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
}

# Also free ports (covers orphaned children / ShowWindows mode)
Stop-PortListeners 8000
Stop-PortListeners 8001
Stop-PortListeners 5173

# Gate instance lock
$lock = Join-Path $env:LOCALAPPDATA "gate-ai-trader\instance.lock"
if (Test-Path $lock) {
  Remove-Item $lock -Force -ErrorAction SilentlyContinue
  Write-Host "  cleared instance.lock" -ForegroundColor DarkGray
}

Start-Sleep -Seconds 1
Write-Host ""
foreach ($p in 8000, 8001, 5173) {
  if (Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue) {
    Write-Host "  :$p still listening" -ForegroundColor Red
  } else {
    Write-Host "  :$p free" -ForegroundColor Green
  }
}
