@echo off
rem Double-click to remove RamPlayer's shortcuts, Open with entries and Nuke menu entry.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall.ps1" %*
echo.
pause
