@echo off
rem Install gretong from this checkout (or from GitHub when run standalone).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
if errorlevel 1 exit /b 1
