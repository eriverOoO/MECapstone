@echo off
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0arduino\flash_via_pi.ps1" %*
pause
