@echo off
setlocal EnableDelayedExpansion

rem Resolve LOGIC root relative to this script (updater\updater.bat -> ..\)
set "UPDATER_DIR=%~dp0"
for %%I in ("%UPDATER_DIR%..") do set "LOGIC_ROOT=%%~fI"

rem Preferred relative path to bundled standalone Python
set "PY_EXE=%LOGIC_ROOT%\python\cpython-3.13-windows-x86_64-none\python.exe"

rem Fallback: find newest cpython-3.13* directory if junction is absent
if not exist "%PY_EXE%" (
    for /d %%D in ("%LOGIC_ROOT%\python\cpython-3.13*") do (
        if exist "%%~fD\python.exe" set "PY_EXE=%%~fD\python.exe"
    )
)

if not exist "%PY_EXE%" (
    echo [updater] Standalone Python not found under "%LOGIC_ROOT%\python\".
    echo [updater] Run install.ps1 first to set up LOGIC's private Python 3.13.
    exit /b 1
)

set "PYTHONNOUSERSITE=1"
"%PY_EXE%" "%UPDATER_DIR%updater.py" %*
exit /b %ERRORLEVEL%
