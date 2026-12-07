@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0preview.ps1" -OpenEditor
if errorlevel 1 pause
