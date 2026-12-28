@echo off
setlocal
cd /d "%~dp0"

set "SCRIPT=ColorSplash_SaveEditor.py"

where py >nul 2>&1
if %errorlevel%==0 (
    py -3 "%SCRIPT%"
) else (
    where python >nul 2>&1
    if %errorlevel%==0 (
        python "%SCRIPT%"
    ) else (
        echo [ERROR] Python 3 was not found on this system.
        echo Install Python 3 from https://www.python.org/downloads/ and try again.
        pause
        exit /b 1
    )
)

if %errorlevel% neq 0 (
    echo.
    echo [ERROR] %SCRIPT% exited with code %errorlevel%.
    pause
    exit /b %errorlevel%
)