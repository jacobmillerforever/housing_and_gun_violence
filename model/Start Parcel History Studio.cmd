@echo off
setlocal
pushd "%~dp0.."
set "viewer_python=python"
if exist ".venv-model\Scripts\python.exe" set "viewer_python=.venv-model\Scripts\python.exe"
if exist ".venv\Scripts\python.exe" set "viewer_python=.venv\Scripts\python.exe"
"%viewer_python%" model\viewer.py --open
set "viewer_status=%errorlevel%"
if not "%viewer_status%"=="0" pause
popd
exit /b %viewer_status%
