$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot\gold-backend
if (-not (Test-Path .\.venv)) {
  python -m venv .venv
}
.\.venv\Scripts\python -m pip install -r requirements.txt
$env:PYTHONPATH = (Resolve-Path .).Path
New-Item -ItemType Directory -Force -Path .\data | Out-Null
.\.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8001
