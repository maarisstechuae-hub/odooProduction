@echo off
rem Double-click or run from a console. Elevates to Administrator automatically.
net session >nul 2>&1
if errorlevel 1 (
  powershell -NoProfile -Command "Start-Process -Verb RunAs -FilePath '%~f0' -ArgumentList '%*'"
  exit /b
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\restart.ps1" %*
echo %cmdcmdline% | find /i "%~nx0" >nul && pause
