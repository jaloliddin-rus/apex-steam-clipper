@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
set "FIRST_ARG=%~1"
if exist "dist\ApexClipper\ApexClipper.exe" goto run_dist
goto run_venv

:run_dist
start "" "dist\ApexClipper\ApexClipper.exe" %*
if errorlevel 1 goto fail
popd
exit /b 0

:run_venv
if not exist ".venv\Scripts\pythonw.exe" (
    echo Missing .venv\Scripts\pythonw.exe. Create the project virtual environment first.
    goto fail
)
if not exist "run_app.py" (
    echo Missing run_app.py.
    goto fail
)
start "" ".venv\Scripts\pythonw.exe" -I "run_app.py" %*
if errorlevel 1 goto fail
popd
exit /b 0

:fail
if not defined FIRST_ARG pause
popd
exit /b 1
