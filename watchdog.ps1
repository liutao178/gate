# Gate AI Trader external watchdog - register via Task Scheduler every 1 min.
# Checks heartbeat file; restarts backend if stale > 60s.
#
# It is also the only periodic hook on this box, so it owns log hygiene:
#   * watchdog.log is opened per write, so it can always be renamed;
#   * app logs are rotated whenever nobody is holding them open;
#   * a RUNNING process holds its log open (Start-Process redirection opens the file with
#     FileShare.Read), so it can be copied but NOT truncated or renamed. The only way to reclaim
#     a runaway log is the restart path, which rotates the file it just freed.
#
# Keep this file ASCII-only: Windows PowerShell 5.1 reads BOM-less .ps1 with the ANSI codepage.

$ErrorActionPreference = "Stop"
$AppData = Join-Path $env:LOCALAPPDATA "gate-ai-trader"
$Heartbeat = Join-Path $AppData "watchdog.heartbeat"
$SelfLog = Join-Path $AppData "watchdog.log"
$CooldownFile = Join-Path $AppData "last-log-restart"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$BackendScript = Join-Path $Root "start-backend.ps1"
$LogDir = Join-Path $Root ".run\logs"
$GateOut = Join-Path $LogDir "gate.out.log"
$GateErr = Join-Path $LogDir "gate.err.log"

$StaleMs = 60000
$GatePort = 8000
# Only the Gate backend (:8000) writes this heartbeat, so only it may be killed.
# gold-backend (:8001) runs the same `-m uvicorn app.main:app` command line; matching on the
# module name alone killed both channels and nothing restarted the gold one.
$GateCmdLine = 'app\.main.*--port[ =]+' + $GatePort + '(\s|$)'

$MaxAppLogBytes = 50MB
$MaxSelfLogBytes = 2MB
$KeepArchives = 3
$LogRestartCooldownSec = 1800

function Write-Log($msg) {
  $line = "{0:u} {1}" -f (Get-Date).ToUniversalTime(), $msg
  New-Item -ItemType Directory -Force -Path $AppData | Out-Null
  Add-Content -Path $SelfLog -Value $line
}

function Rotate-LogFile([string]$Path) {
  # Rename $Path to "<name>.yyyyMMdd-HHmmss", keep the newest $KeepArchives archives.
  # Returns $true only when the file was really rotated - a locked file returns $false.
  if (-not (Test-Path -LiteralPath $Path)) { return $false }
  $item = Get-Item -LiteralPath $Path -ErrorAction SilentlyContinue
  if (-not $item -or $item.Length -le 0) { return $false }
  $dest = "{0}.{1:yyyyMMdd-HHmmss}" -f $Path, (Get-Date)
  try {
    Move-Item -LiteralPath $Path -Destination $dest -ErrorAction Stop
  } catch {
    return $false
  }
  $dir = Split-Path -Parent $Path
  $pattern = (Split-Path -Leaf $Path) + ".20*"
  Get-ChildItem -LiteralPath $dir -Filter $pattern -File -ErrorAction SilentlyContinue |
    Sort-Object LastWriteTime -Descending |
    Select-Object -Skip $KeepArchives |
    ForEach-Object { try { Remove-Item -LiteralPath $_.FullName -Force -ErrorAction Stop } catch {} }
  return $true
}

function Get-LogBytes([string[]]$Paths) {
  $sum = [int64]0
  foreach ($p in $Paths) {
    if (Test-Path -LiteralPath $p) { $sum += (Get-Item -LiteralPath $p).Length }
  }
  return $sum
}

function Stop-GateProcesses {
  $targets = @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" |
    Where-Object { $_.CommandLine -match $GateCmdLine })
  if ($targets.Count -eq 0) {
    Write-Log "no :${GatePort} process matched"
  }
  foreach ($p in $targets) {
    Write-Log "stopping gate backend pid=$($p.ProcessId)"
    try { Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop }
    catch { Write-Log "stop failed pid=$($p.ProcessId): $($_.Exception.Message)" }
  }
  return $targets.Count
}

function Start-Gate {
  # Rotate what the previous run left behind (its handles are gone by now), then restart with the
  # output going to the same files. A watchdog restart used to produce NO log at all: the helper
  # script was launched without redirection into a hidden console window.
  New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
  Rotate-LogFile $GateOut | Out-Null
  Rotate-LogFile $GateErr | Out-Null
  try {
    Start-Process powershell -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $BackendScript) `
      -WindowStyle Hidden `
      -RedirectStandardOutput $GateOut `
      -RedirectStandardError $GateErr `
      -ErrorAction Stop | Out-Null
    Write-Log "started gate backend (logs -> $LogDir)"
    return $true
  } catch {
    # A watchdog that dies instead of reporting is worse than one that failed to restart.
    Write-Log "FAILED to start gate backend: $($_.Exception.Message)"
    return $false
  }
}

New-Item -ItemType Directory -Force -Path $AppData | Out-Null
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

# --- log hygiene -------------------------------------------------------------
if ((Get-LogBytes @($SelfLog)) -gt $MaxSelfLogBytes) {
  Rotate-LogFile $SelfLog | Out-Null
}

# Anything over the cap that nobody is holding open gets archived right here.
Get-ChildItem -LiteralPath $LogDir -Filter *.log -File -ErrorAction SilentlyContinue |
  Where-Object { $_.Length -gt $MaxAppLogBytes } |
  ForEach-Object {
    if (Rotate-LogFile $_.FullName) {
      Write-Log ("rotated {0} ({1} MB)" -f $_.Name, [int]($_.Length / 1MB))
    }
  }

# Whatever still exceeds the cap is held open by a live process; only a restart frees it.
$gateLogBytes = Get-LogBytes @($GateOut, $GateErr)
if ($gateLogBytes -gt $MaxAppLogBytes) {
  $nowSec = [int64][DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
  $lastSec = [int64]0
  if (Test-Path -LiteralPath $CooldownFile) {
    try { $lastSec = [int64](Get-Content -LiteralPath $CooldownFile -Raw).Trim() } catch { $lastSec = [int64]0 }
  }
  if (($nowSec - $lastSec) -ge $LogRestartCooldownSec) {
    Write-Log ("gate logs {0} MB are held open - restarting to rotate" -f [int]($gateLogBytes / 1MB))
    Set-Content -LiteralPath $CooldownFile -Value $nowSec
    Stop-GateProcesses | Out-Null
    Start-Sleep -Seconds 2
    Start-Gate | Out-Null
    exit 0
  }
  Write-Log ("gate logs {0} MB, rotation suppressed by cooldown" -f [int]($gateLogBytes / 1MB))
}

# --- liveness ----------------------------------------------------------------
if (-not (Test-Path $Heartbeat)) {
  Write-Log "heartbeat missing - starting backend"
  Start-Gate | Out-Null
  exit 0
}

try {
  $ts = [int64](Get-Content $Heartbeat -Raw).Trim()
} catch {
  Write-Log "heartbeat unreadable - restart"
  Start-Gate | Out-Null
  exit 0
}

$now = [int64]([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds())
$age = $now - $ts
if ($age -gt $StaleMs) {
  Write-Log "heartbeat stale ${age}ms - restarting backend"
  Stop-GateProcesses | Out-Null
  Start-Sleep -Seconds 2
  Start-Gate | Out-Null
} else {
  Write-Log "ok age=${age}ms"
}
