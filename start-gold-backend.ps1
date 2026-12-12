$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot\gold-backend
if (-not (Test-Path .\.venv)) {
  python -m venv .venv
}
# Install the lock, not the floors: requirements.txt says what is allowed, the lock says what runs.
.\.venv\Scripts\python -m pip install -r requirements.lock
$env:PYTHONPATH = (Resolve-Path .).Path
New-Item -ItemType Directory -Force -Path .\data | Out-Null
.\.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8001
