@echo off
setlocal EnableExtensions
title TradeBot - Dashboard + Engine + API
set "ROOT=%~dp0"
set "FRONTEND=%ROOT%frontend"
set "BACKEND=%ROOT%backend"

echo.
echo ==========================================
echo   TradeBot - Full Dashboard Startup
echo ==========================================
echo.

where node >nul 2>nul
if errorlevel 1 (
  echo ERROR: Node.js 20.19+ or 22.12+ is required.
  echo Install Node.js LTS, then reopen this terminal.
  pause
  exit /b 1
)
where corepack >nul 2>nul
if errorlevel 1 (
  echo ERROR: Corepack was not found. Install Node.js LTS with Corepack enabled.
  pause
  exit /b 1
)

if not exist "%BACKEND%\.venv\Scripts\python.exe" (
  echo ERROR: Backend virtual environment is missing.
  echo Run setup_windows.bat once, then run this file again.
  pause
  exit /b 1
)
if not exist "%BACKEND%\.env" (
  echo ERROR: backend\.env is missing.
  echo Copy backend\.env.example to backend\.env and configure it locally.
  pause
  exit /b 1
)

pushd "%FRONTEND%"
if not exist "node_modules" (
  echo Installing frontend packages from pnpm-lock.yaml...
  call corepack pnpm install --frozen-lockfile
  if errorlevel 1 (
    echo ERROR: Frontend dependency installation failed.
    popd
    pause
    exit /b 1
  )
)
echo Building React dashboard...
call corepack pnpm build
if errorlevel 1 (
  echo ERROR: React dashboard build failed. API will NOT be started in API-only mode.
  popd
  pause
  exit /b 1
)
if not exist "dist\index.html" (
  echo ERROR: Frontend build did not produce dist\index.html.
  popd
  pause
  exit /b 1
)
popd

echo.
echo Starting FastAPI, trading engine and compiled React dashboard...
echo Dashboard: http://127.0.0.1:8000
echo API docs:  http://127.0.0.1:8000/docs (development mode only)
echo Press Ctrl+C to stop.
echo.
pushd "%BACKEND%"
".venv\Scripts\python.exe" -m src.main
set "EXIT_CODE=%ERRORLEVEL%"
popd
if not "%EXIT_CODE%"=="0" (
  echo TradeBot stopped with exit code %EXIT_CODE%.
  pause
)
exit /b %EXIT_CODE%
