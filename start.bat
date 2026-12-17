@echo off
title StreamVault
cd /d "%~dp0"
where python >nul 2>nul || (echo Python 3.10+ is required: https://www.python.org/downloads/ & pause & exit /b 1)
where ffmpeg >nul 2>nul || echo WARNING: ffmpeg not found. Install it with:  winget install Gyan.FFmpeg   (then reopen this window)
if not exist ".venv\Scripts\python.exe" (
  echo First run: setting up...
  python -m venv .venv || (pause & exit /b 1)
  ".venv\Scripts\python.exe" -m pip install --upgrade pip >nul
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt || (pause & exit /b 1)
)
rem keep yt-dlp current - sites change often and old versions break
".venv\Scripts\python.exe" -m pip install -q -U "yt-dlp[default,curl-cffi]" >nul 2>nul
rem make sure newly added packages are installed in an existing setup
".venv\Scripts\python.exe" -m pip install -q -r requirements.txt >nul 2>nul
".venv\Scripts\python.exe" streamvault.py %*
set SVEXIT=%errorlevel%
if not defined SV_NOPAUSE pause
exit /b %SVEXIT%
