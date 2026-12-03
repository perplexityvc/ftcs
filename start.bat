@echo off
setlocal
SET VENV_NAME=ftcs
SET REQ_FILE=requirements.txt
SET REQ_STAMP=%VENV_NAME%\requirements.installed

:: Always run from the folder this file is in (double-click, shortcut, etc.)
cd /d "%~dp0"

:: 1. Create the virtual environment once
IF EXIST "%VENV_NAME%\Scripts\python.exe" (
    echo [INFO] Virtual environment '%VENV_NAME%' found.
) ELSE (
    echo [INFO] Creating virtual environment '%VENV_NAME%'...
    python -m venv %VENV_NAME%
    IF ERRORLEVEL 1 (
        echo [ERROR] Failed to create the virtual environment. Ensure Python is installed and in your PATH.
        pause
        exit /b 1
    )
    echo [SUCCESS] Virtual environment created.
)

:: 2. Install dependencies on first run, or when requirements.txt has changed
IF EXIST "%REQ_FILE%" (
    fc /b "%REQ_FILE%" "%REQ_STAMP%" >nul 2>&1
    IF ERRORLEVEL 1 (
        echo [INFO] Installing dependencies from %REQ_FILE%...
        "%VENV_NAME%\Scripts\python.exe" -m pip install -r %REQ_FILE%
        IF ERRORLEVEL 1 (
            echo [ERROR] Failed to install dependencies. Check the internet connection and try again.
            pause
            exit /b 1
        )
        copy /y "%REQ_FILE%" "%REQ_STAMP%" >nul
        echo [SUCCESS] Dependencies installed.
    ) ELSE (
        echo [INFO] Dependencies already installed.
    )
) ELSE (
    echo [WARNING] '%REQ_FILE%' not found. Skipping dependency installation.
)

:: 3. Start the tool
echo [INFO] Starting FTCS...
"%VENV_NAME%\Scripts\python.exe" automgui.py
IF ERRORLEVEL 1 (
    echo.
    echo [ERROR] FTCS stopped with an error. Please send a screenshot of this window.
    pause
    exit /b 1
)
endlocal
