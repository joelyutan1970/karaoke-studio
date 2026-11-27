@echo off
setlocal
title Karaoke Studio
cd /d "%~dp0"

if not exist "venv\Scripts\python.exe" (
  echo Karaoke Studio is not set up yet. Please run "Install.bat" first.
  pause
  exit /b 1
)

set "KARAOKE_WORK_DIR=%~dp0karaoke_work"
echo Starting Karaoke Studio... your web browser will open in a moment.
echo.
echo Keep this window open while you use the app. Close it to stop the app.
echo (If Karaoke Studio is already open in another black window, just use that one.)
echo Your finished videos are saved in the "karaoke_work\outputs" folder.
echo.
"venv\Scripts\python.exe" -m streamlit run app.py --server.address localhost --server.maxUploadSize 1024 --browser.gatherUsageStats false
pause
