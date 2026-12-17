@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
set "FIRST_ARG=%~1"
if not exist ".venv\Scripts\python.exe" (
    echo Missing .venv\Scripts\python.exe. Create the project virtual environment first.
    if not defined FIRST_ARG pause
    popd
    exit /b 1
)
if not exist "apex_clipper\__main__.py" (
    echo Missing apex_clipper\__main__.py.
    if not defined FIRST_ARG pause
    popd
    exit /b 1
)
".venv\Scripts\python.exe" -m apex_clipper watch %*
if errorlevel 1 (
    echo Apex Clipper watcher command failed.
    if not defined FIRST_ARG pause
    popd
    exit /b 1
)
if not defined FIRST_ARG pause
popd
exit /b 0
