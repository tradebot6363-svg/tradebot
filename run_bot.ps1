$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$frontend = Join-Path $root "frontend"
$backend = Join-Path $root "backend"
$python = Join-Path $backend ".venv\Scripts\python.exe"

Write-Host "`n=== TradeBot: Full Dashboard + Engine + API ===" -ForegroundColor Cyan

if (-not (Get-Command node -ErrorAction SilentlyContinue)) {
  throw "Node.js 20.19+ or 22.12+ is required. Install Node.js LTS first."
}
if (-not (Get-Command corepack -ErrorAction SilentlyContinue)) {
  throw "Corepack is required to install the locked pnpm dependencies."
}
if (-not (Test-Path $python)) {
  throw "Backend environment missing. Run setup_windows.bat first."
}
if (-not (Test-Path (Join-Path $backend ".env"))) {
  throw "backend\.env missing. Copy backend\.env.example to backend\.env and configure it locally."
}

Push-Location $frontend
try {
  if (-not (Test-Path "node_modules")) {
    Write-Host "Installing frontend dependencies..." -ForegroundColor Yellow
    & corepack pnpm install --frozen-lockfile
    if ($LASTEXITCODE -ne 0) { throw "Frontend dependency installation failed." }
  }
  Write-Host "Building React dashboard..." -ForegroundColor Yellow
  & corepack pnpm build
  if ($LASTEXITCODE -ne 0) { throw "Frontend build failed. Refusing to start API-only mode." }
  if (-not (Test-Path "dist\index.html")) { throw "Frontend build did not create dist\index.html." }
}
finally {
  Pop-Location
}

Write-Host "Starting FastAPI + trading engine + React dashboard..." -ForegroundColor Green
Write-Host "Dashboard: http://127.0.0.1:8000"
Write-Host "API docs:  http://127.0.0.1:8000/docs (development mode only)"
Push-Location $backend
try {
  & $python -m src.main
  if ($LASTEXITCODE -ne 0) { throw "TradeBot exited with code $LASTEXITCODE" }
}
finally {
  Pop-Location
}
