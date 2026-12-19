$ErrorActionPreference = "Stop"

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
  throw "Python 3.11+ is required. Install it from https://www.python.org/downloads/ and enable Add Python to PATH."
}

python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip install -e . --no-deps
.\.venv\Scripts\playwright.exe install chromium

if (-not (Test-Path .env)) { Copy-Item .env.example .env }
Write-Host "Stage 1 Python environment installed. Edit .env, then start PostgreSQL with: docker compose up -d"
Write-Host "Next: .\.venv\Scripts\gie.exe init-db"
