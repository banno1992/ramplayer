@echo off
rem Double-click to install (or update/repair) RamPlayer for this Windows user.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
echo.
pause
