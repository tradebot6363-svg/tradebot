@echo off
setlocal EnableExtensions
title TradeBot - First Time Setup
set "ROOT=%~dp0"
set "BACKEND=%ROOT%backend"
set "FRONTEND=%ROOT%frontend"

where py >nul 2>nul
if errorlevel 1 (
  echo ERROR: Python 3.11+ launcher (py) is required.
  pause
  exit /b 1
)
where node >nul 2>nul
if errorlevel 1 (
  echo ERROR: Node.js 20.19+ or 22.12+ is required.
  pause
  exit /b 1
)
where corepack >nul 2>nul
if errorlevel 1 (
  echo ERROR: Corepack is required.
  pause
  exit /b 1
)

if not exist "%BACKEND%\.venv\Scripts\python.exe" (
  py -3 -m venv "%BACKEND%\.venv"
  if errorlevel 1 goto :fail
)
"%BACKEND%\.venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 goto :fail
"%BACKEND%\.venv\Scripts\python.exe" -m pip install -e "%BACKEND%[dev]"
if errorlevel 1 goto :fail

pushd "%FRONTEND%"
call corepack pnpm install --frozen-lockfile
if errorlevel 1 (
  popd
  goto :fail
)
call corepack pnpm build
if errorlevel 1 (
  popd
  goto :fail
)
popd

if not exist "%BACKEND%\.env" copy "%BACKEND%\.env.example" "%BACKEND%\.env"
echo.
echo Setup completed. Edit backend\.env with your own broker credentials locally.
echo Then run run_bot.bat.
pause
exit /b 0

:fail
echo.
echo SETUP FAILED. Read the error above, correct it, and run setup_windows.bat again.
pause
exit /b 1
