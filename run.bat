@echo off
chcp 65001 >nul
title OwO Bot - Stydis
cd /d "%~dp0"

:loop
echo [%date% %time%] Starting bot...
python main.py %*
set EXIT_CODE=%ERRORLEVEL%

if %EXIT_CODE%==0 (
    echo.
    echo Bot stopped normally.
    goto end
)
if %EXIT_CODE%==2 (
    echo.
    echo ERROR: Invalid token. Fix settings.json and try again.
    goto end
)
if %EXIT_CODE%==3 (
    echo.
    echo ERROR: Channel not found. Fix settings.json and try again.
    goto end
)
if %EXIT_CODE%==4 (
    echo.
    echo ERROR: Missing packages. Run: python -m pip install -r requirements.txt
    goto end
)
if %EXIT_CODE%==6 (
    echo.
    echo ERROR: Stydis is already running. Only one account can run at a time.
    goto end
)

echo.
echo Bot exited with code %EXIT_CODE%.
echo Press any key to restart, or close the window to stop.
pause
goto loop

:end
echo.
echo Press any key to exit.
pause
