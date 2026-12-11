@echo off
setlocal
pushd "%~dp0..\.." || exit /b 1
set "review_python=.venv\Scripts\python.exe"
if not exist "%review_python%" set "review_python=python"
"%review_python%" sites\chicago-land\preview_citywide.py --owner-editor --open-editor --port 8780
set "review_status=%errorlevel%"
if not "%review_status%"=="0" pause
popd
exit /b %review_status%
