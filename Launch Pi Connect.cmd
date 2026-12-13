@echo off
setlocal
if exist "%~dp0card_vision\.venv\Scripts\pythonw.exe" (
    start "" "%~dp0card_vision\.venv\Scripts\pythonw.exe" "%~dp0pi_connect\app.py"
    exit /b
)
if exist "C:\msys64\ucrt64\bin\pythonw.exe" (
    start "" "C:\msys64\ucrt64\bin\pythonw.exe" "%~dp0pi_connect\app.py"
    exit /b
)
where pythonw.exe >nul 2>nul
if errorlevel 1 (
    echo Python with Tkinter is required to open Pi Connect.
    pause
    exit /b 1
)
start "" pythonw.exe "%~dp0pi_connect\app.py"
