# One-shot launcher: Gate :8000 + Gold :8001 + Frontend :5173
# Default: background / no console windows (logs under .run\logs)
#
# Usage:
#   .\start-all.ps1
#   .\start-all.ps1 -NoGold
#   .\start-all.ps1 -SkipInstall
#   .\start-all.ps1 -Force              # kill ports first, then start
#   .\start-all.ps1 -ShowWindows        # visible PowerShell per service (debug)
#   .\stop-all.ps1
#
# Windows 10 note: start-all.cmd wraps this file with -ExecutionPolicy Bypass, so a
# default Restricted/AllSigned machine can still launch it by double-clicking.
# Keep this file pure ASCII: Windows PowerShell 5.1 reads BOM-less scripts with the
# system ANSI code page (GBK on Chinese Windows), which mangles any non-ASCII byte.

param(
  [switch]$NoGold,
  [switch]$SkipInstall,
  [switch]$Force,
  [switch]$ShowWindows
)

$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot
$RunDir = Join-Path $Root ".run"
$LogDir = Join-Path $RunDir "logs"
$PidFile = Join-Path $RunDir "pids.json"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

# Get-NetTCPConnection is present on Windows 8+ but missing on stripped-down images and
# was absent before PowerShell 3.0. Fall back to parsing netstat so the launcher never
# dies with "command not found" on an otherwise healthy machine.
function Get-ListenerPids([int]$Port) {
  if (Get-Command Get-NetTCPConnection -ErrorAction SilentlyContinue) {
    return @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
      Select-Object -ExpandProperty OwningProcess -Unique)
  }
  $found = @()
  foreach ($line in (netstat -ano -p tcp 2>$null)) {
    if ($line -match '^\s*TCP\s+\S+:(\d+)\s+\S+\s+LISTENING\s+(\d+)\s*$') {
      if ([int]$Matches[1] -eq $Port) { $found += [int]$Matches[2] }
    }
  }
  return @($found | Sort-Object -Unique)
}

function Test-PortInUse([int]$Port) {
  return [bool]((Get-ListenerPids $Port).Count -gt 0)
}

function Stop-PortListeners([int]$Port) {
  $pids = Get-ListenerPids $Port
  foreach ($procId in $pids) {
    if ($procId -and $procId -ne 0) {
      Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
      Write-Host "  stopped PID $procId on :$Port" -ForegroundColor DarkYellow
    }
  }
}

function Assert-Python {
  $py = Get-Command python -ErrorAction SilentlyContinue
  if (-not $py -or -not $py.Source) {
    throw "python not found on PATH. Install Python 3.11+ and tick 'Add python.exe to PATH', then open a new terminal."
  }
  return $py.Source
}

function Ensure-GateBackend {
  Set-Location $Root\backend
  if (-not (Test-Path .\.venv)) {
    $python = Assert-Python
    Write-Host "  creating backend venv..." -ForegroundColor DarkGray
    & $python -m venv .venv
    if (-not (Test-Path .\.venv\Scripts\python.exe)) {
      throw "failed to create backend venv. If python is the Microsoft Store stub, install Python from python.org instead."
    }
  }
  if (-not $SkipInstall) {
    # Install the lock, not the floors: requirements.txt says what is allowed, the lock says what runs.
    .\.venv\Scripts\python -m pip install -r requirements.lock
  }
}

function Ensure-GoldBackend {
  Set-Location $Root\gold-backend
  if (-not (Test-Path .\.venv)) {
    $python = Assert-Python
    Write-Host "  creating gold-backend venv..." -ForegroundColor DarkGray
    & $python -m venv .venv
    if (-not (Test-Path .\.venv\Scripts\python.exe)) {
      throw "failed to create gold-backend venv. See the backend error above."
    }
  }
  New-Item -ItemType Directory -Force -Path .\data | Out-Null
  if (-not $SkipInstall) {
    .\.venv\Scripts\python -m pip install -r requirements.lock
  }
}

function Ensure-Frontend {
  Set-Location $Root\frontend
  if (-not (Test-Path .\node_modules)) { npm install }
}

function Start-ServiceWindow {
  param([string]$Title, [string]$WorkDir, [string]$Command)
  $ps = @"
`$Host.UI.RawUI.WindowTitle = '$Title'
Set-Location '$WorkDir'
$Command
"@
  Start-Process powershell -ArgumentList @(
    "-NoExit",
    "-ExecutionPolicy", "Bypass",
    "-Command", $ps
  ) | Out-Null
}

function Start-HiddenProcess {
  param(
    [string]$Name,
    [string]$FilePath,
    [string[]]$ArgumentList,
    [string]$WorkingDirectory,
    [hashtable]$Environment = @{}
  )
  $outLog = Join-Path $LogDir "$Name.out.log"
  $errLog = Join-Path $LogDir "$Name.err.log"
  Remove-Item $outLog, $errLog -Force -ErrorAction SilentlyContinue

  $saved = @{}
  foreach ($key in $Environment.Keys) {
    $saved[$key] = [Environment]::GetEnvironmentVariable($key, "Process")
    [Environment]::SetEnvironmentVariable($key, [string]$Environment[$key], "Process")
  }
  try {
    $proc = Start-Process -FilePath $FilePath `
      -ArgumentList $ArgumentList `
      -WorkingDirectory $WorkingDirectory `
      -WindowStyle Hidden `
      -RedirectStandardOutput $outLog `
      -RedirectStandardError $errLog `
      -PassThru
  } finally {
    foreach ($key in $saved.Keys) {
      [Environment]::SetEnvironmentVariable($key, $saved[$key], "Process")
    }
  }

  return [pscustomobject]@{
    name = $Name
    pid  = $proc.Id
    out  = $outLog
    err  = $errLog
  }
}

if ($Force) {
  Write-Host "==> -Force: freeing ports..." -ForegroundColor Cyan
  Stop-PortListeners 8000
  if (-not $NoGold) { Stop-PortListeners 8001 }
  Stop-PortListeners 5173
  Start-Sleep -Seconds 1
}

Write-Host "==> Preparing dependencies..." -ForegroundColor Cyan
Ensure-GateBackend
if (-not $NoGold) { Ensure-GoldBackend }
Ensure-Frontend
Set-Location $Root

$mode = if ($ShowWindows) { "visible windows" } else { "background (no console)" }
Write-Host "==> Starting services ($mode)..." -ForegroundColor Cyan

$started = @()
$pidRecords = @()
if (Test-Path $PidFile) {
  try {
    $existing = Get-Content $PidFile -Raw | ConvertFrom-Json
    if ($existing -is [System.Array]) { $pidRecords = @($existing) }
    elseif ($null -ne $existing) { $pidRecords = @($existing) }
  } catch {
    $pidRecords = @()
  }
}

if (Test-PortInUse 8000) {
  Write-Host "  Gate :8000 already running - skip (use -Force to restart)" -ForegroundColor Yellow
} else {
  if ($ShowWindows) {
    Start-ServiceWindow -Title "Gate Backend :8000" -WorkDir "$Root\backend" -Command @"
`$env:PYTHONPATH = (Resolve-Path .).Path
.\.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
"@
  } else {
    $rec = Start-HiddenProcess -Name "gate" `
      -FilePath "$Root\backend\.venv\Scripts\python.exe" `
      -ArgumentList @("-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8000") `
      -WorkingDirectory "$Root\backend" `
      -Environment @{ PYTHONPATH = "$Root\backend" }
    $pidRecords = @($pidRecords | Where-Object { $_.name -ne "gate" }) + $rec
    Write-Host "  Gate PID $($rec.pid)  log .run\logs\gate.*.log" -ForegroundColor DarkGray
  }
  $started += "Gate"
}

if (-not $NoGold) {
  if (Test-PortInUse 8001) {
    Write-Host "  Gold :8001 already running - skip (use -Force to restart)" -ForegroundColor Yellow
  } else {
    if ($ShowWindows) {
      Start-ServiceWindow -Title "Gold Backend :8001" -WorkDir "$Root\gold-backend" -Command @"
`$env:PYTHONPATH = (Resolve-Path .).Path
.\.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8001
"@
    } else {
      $rec = Start-HiddenProcess -Name "gold" `
        -FilePath "$Root\gold-backend\.venv\Scripts\python.exe" `
        -ArgumentList @("-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8001") `
        -WorkingDirectory "$Root\gold-backend" `
        -Environment @{ PYTHONPATH = "$Root\gold-backend" }
      $pidRecords = @($pidRecords | Where-Object { $_.name -ne "gold" }) + $rec
      Write-Host "  Gold PID $($rec.pid)  log .run\logs\gold.*.log" -ForegroundColor DarkGray
    }
    $started += "Gold"
  }
}

if (Test-PortInUse 5173) {
  Write-Host "  Frontend :5173 already running - skip (use -Force to restart)" -ForegroundColor Yellow
} else {
  if ($ShowWindows) {
    Start-ServiceWindow -Title "Frontend :5173" -WorkDir "$Root\frontend" -Command "npm run dev"
  } else {
    # nvm / portable Node may expose npm.exe instead of npm.cmd
    $npmCmd = $null
    foreach ($name in @("npm.cmd", "npm.exe", "npm")) {
      $cmd = Get-Command $name -ErrorAction SilentlyContinue
      if ($cmd -and $cmd.Source -and (Test-Path $cmd.Source)) {
        $npmCmd = $cmd.Source
        break
      }
    }
    if (-not $npmCmd) {
      throw "npm not found on PATH (checked npm.cmd / npm.exe). Install Node or open a shell where npm works."
    }
    $rec = Start-HiddenProcess -Name "frontend" `
      -FilePath $npmCmd `
      -ArgumentList @("run", "dev", "--", "--host", "127.0.0.1", "--port", "5173") `
      -WorkingDirectory "$Root\frontend"
    $pidRecords = @($pidRecords | Where-Object { $_.name -ne "frontend" }) + $rec
    Write-Host "  Frontend PID $($rec.pid)  log .run\logs\frontend.*.log" -ForegroundColor DarkGray
  }
  $started += "Frontend"
}

if (-not $ShowWindows) {
  ,$pidRecords | ConvertTo-Json -Depth 4 | Set-Content -Path $PidFile -Encoding UTF8
}

Write-Host ""
if ($started.Count -gt 0) {
  Write-Host "Launched: $($started -join ', ')" -ForegroundColor Green
} else {
  Write-Host "Nothing new launched - all ports already in use." -ForegroundColor Green
}
Write-Host "  Frontend  http://127.0.0.1:5173"
Write-Host "  Gate      http://127.0.0.1:8000/health/ready"
if (-not $NoGold) {
  Write-Host "  Gold      http://127.0.0.1:8001/health/ready"
}
Write-Host ""
if (-not $ShowWindows) {
  Write-Host "No extra consoles. Stop with:  .\stop-all.ps1" -ForegroundColor DarkGray
  Write-Host "Logs: $LogDir" -ForegroundColor DarkGray
} else {
  Write-Host "Close each service window to stop that process (or .\stop-all.ps1)." -ForegroundColor DarkGray
}
