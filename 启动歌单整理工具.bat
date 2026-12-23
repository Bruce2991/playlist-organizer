@echo off
cd /d "%~dp0"
set "TARGET="
for %%f in ("*.pyw") do if not defined TARGET set "TARGET=%%~ff"
if not defined TARGET (
  echo [ERROR] .pyw file not found in this folder.
  pause
  exit /b 1
)
where pyw >nul 2>nul
if errorlevel 1 (
  start "" py "%TARGET%"
) else (
  start "" pyw "%TARGET%"
)
