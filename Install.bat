@echo off
setlocal EnableExtensions
title Karaoke Studio - Setup
cd /d "%~dp0"

echo ============================================
echo   Karaoke Studio - one-time setup
echo ============================================
echo.
echo This needs an internet connection and may take 10-30 minutes.
echo Please keep this window open until it says "Setup complete".
echo.

if not exist "requirements.txt" (
  echo Please extract the whole ZIP file first, then run this setup again.
  pause
  exit /b 1
)

rem ---------------- 1. Find (or install) Python 3.10 - 3.12 ----------------
set "PY="
for %%V in (3.12 3.11 3.10) do (
  if not defined PY (
    py -%%V --version >nul 2>&1 && set "PY=py -%%V"
  )
)
if defined PY goto have_python

where python >nul 2>&1
if errorlevel 1 goto install_python
python -c "import sys; sys.exit(0 if (3,10) <= sys.version_info[:2] <= (3,12) else 1)" >nul 2>&1
if errorlevel 1 goto install_python
set "PY=python"
goto have_python

:install_python
echo Python was not found. Downloading Python 3.11 (about 25 MB)...
powershell -NoProfile -ExecutionPolicy Bypass -Command "Invoke-WebRequest -Uri 'https://www.python.org/ftp/python/3.11.9/python-3.11.9-amd64.exe' -OutFile '%TEMP%\python-installer.exe'"
if errorlevel 1 goto fail_download
echo Installing Python (about a minute)...
"%TEMP%\python-installer.exe" /quiet InstallAllUsers=0 PrependPath=1 Include_launcher=0 Include_test=0
if errorlevel 1 goto fail_python
set PY="%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
if not exist %PY% goto fail_python

:have_python
echo.
echo [1/4] Creating a private Python environment...
if not exist "venv\Scripts\python.exe" (
  %PY% -m venv venv
  if errorlevel 1 goto fail_venv
)
set "VPY=%~dp0venv\Scripts\python.exe"

echo.
echo [2/4] Updating installer tools...
"%VPY%" -m pip install --upgrade pip wheel setuptools
if errorlevel 1 goto fail_pip

echo.
echo [3/4] Installing Karaoke Studio components (several GB, please wait)...
"%VPY%" -m pip install torch torchaudio --index-url https://download.pytorch.org/whl/cpu
if errorlevel 1 goto fail_pip
"%VPY%" -m pip install -r requirements.txt
if errorlevel 1 goto fail_pip

echo.
choice /c YN /m "Also install the vocal remover (adds about 1 GB)"
if errorlevel 2 goto skip_separator
"%VPY%" -m pip install "audio-separator[cpu]"
if errorlevel 1 echo Vocal remover could not be installed. The rest of the app will still work.
:skip_separator

echo.
echo [4/4] Creating the desktop shortcut...
if not exist "%USERPROFILE%\.streamlit" mkdir "%USERPROFILE%\.streamlit"
if not exist "%USERPROFILE%\.streamlit\credentials.toml" (
  >"%USERPROFILE%\.streamlit\credentials.toml" echo [general]
  >>"%USERPROFILE%\.streamlit\credentials.toml" echo email = ""
)
powershell -NoProfile -ExecutionPolicy Bypass -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Desktop')+'\Karaoke Studio.lnk'); $s.TargetPath='%~dp0Start Karaoke Studio.bat'; $s.WorkingDirectory='%~dp0'; $s.Description='Karaoke Studio'; $s.Save()"

echo.
echo ============================================
echo   Setup complete!
echo   Open "Karaoke Studio" from your Desktop,
echo   or double-click "Start Karaoke Studio.bat".
echo ============================================
echo.
choice /c YN /m "Start Karaoke Studio now"
if errorlevel 2 exit /b 0
start "" "%~dp0Start Karaoke Studio.bat"
exit /b 0

:fail_download
echo.
echo Could not download Python. Please check your internet connection and run Install.bat again.
pause
exit /b 1

:fail_python
echo.
echo Python could not be installed automatically.
echo Please install Python 3.11 from https://www.python.org/downloads/ (tick "Add python.exe to PATH"),
echo then run Install.bat again.
pause
exit /b 1

:fail_venv
echo.
echo Could not create the Python environment. Please run Install.bat again.
pause
exit /b 1

:fail_pip
echo.
echo A component failed to install. Please check your internet connection and run Install.bat again.
echo If it keeps failing, send a screenshot of this window to the person who shared the app.
pause
exit /b 1
