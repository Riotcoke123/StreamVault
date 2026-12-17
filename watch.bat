@echo off
rem StreamVault live monitor: checks your channels nonstop and starts recording
rem automatically the moment one goes live. Restarts itself if it ever crashes.
title StreamVault - live monitor
cd /d "%~dp0"
set SV_NOPAUSE=1
:loop
call "%~dp0start.bat" watch %*
if "%errorlevel%"=="0" goto :end
if "%errorlevel%"=="3" goto :end
echo.
echo Monitor stopped unexpectedly (code %errorlevel%). Restarting in 30 seconds - close this window to quit.
timeout /t 30 >nul
goto loop
:end
pause
