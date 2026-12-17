@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
set "FIRST_ARG=%~1"
tasklist /FI "IMAGENAME eq ApexClipper.exe" 2>nul | find /I "ApexClipper.exe" >nul
if not errorlevel 1 (
    echo ApexClipper.exe is currently running ^(check the system tray^). Close it before rebuilding.
    if not defined FIRST_ARG pause
    popd
    exit /b 1
)
if not exist ".venv\Scripts\pyinstaller.exe" (
    echo Missing .venv\Scripts\pyinstaller.exe. Run: .venv\Scripts\pip install -r requirements-build.txt
    if not defined FIRST_ARG pause
    popd
    exit /b 1
)
if not exist "ApexClipper.spec" (
    echo Missing ApexClipper.spec.
    if not defined FIRST_ARG pause
    popd
    exit /b 1
)
".venv\Scripts\pyinstaller.exe" --clean --noconfirm --distpath "%~dp0dist" --workpath "%~dp0build" "%~dp0ApexClipper.spec"
if errorlevel 1 (
    echo PyInstaller failed; no standalone app was built.
    if not defined FIRST_ARG pause
    popd
    exit /b 1
)
set "OUT_EXE=%~dp0dist\ApexClipper\ApexClipper.exe"
setlocal EnableDelayedExpansion
echo.
echo Built standalone app at: !OUT_EXE!
endlocal
if not defined FIRST_ARG pause
popd
exit /b 0
