@echo off
setlocal

cd /d "%~dp0"

set "HOST=127.0.0.1"
set "PORT=8080"

where py >nul 2>nul
if %errorlevel%==0 (
    set "PY_CMD=py -3"
) else (
    where python >nul 2>nul
    if errorlevel 1 (
        echo Python was not found.
        echo Please install Python 3 or add it to PATH.
        echo.
        pause
        exit /b 1
    )
    set "PY_CMD=python"
)

echo Starting local request capture server...
echo URL: http://%HOST%:%PORT%/
echo Attachments: %~dp0downloads
echo.
echo Extra args: %*
echo.

%PY_CMD% "%~dp0server.py" --host %HOST% --port %PORT% %*

echo.
echo Server stopped.
pause
