@echo off
setlocal

rem ---------------------------------------------------------------------------
rem Keithley 2400 Multi SourceMeter Panel launcher
rem
rem Double-click this file to create/use a local .venv, install dependencies,
rem and launch the PySide6 application. No Conda, Jupyter, or global packages
rem are required beyond having Python available on PATH for first-time setup.
rem ---------------------------------------------------------------------------

rem Locate the project folder from this BAT file's location.
cd /d "%~dp0"

echo.
echo Keithley 2400 Multi SourceMeter Panel
echo Project folder: %CD%
echo.

rem Create the local virtual environment if it does not already exist.
if not exist ".venv\Scripts\python.exe" (
    echo Creating local virtual environment...
    python -m venv .venv
    if errorlevel 1 (
        echo.
        echo Failed to create the virtual environment.
        echo Make sure Python is installed and available on PATH.
        pause
        exit /b 1
    )
) else (
    echo Using existing local virtual environment.
)

rem Activate the virtual environment for this terminal session.
call ".venv\Scripts\activate.bat"
if errorlevel 1 (
    echo.
    echo Failed to activate the virtual environment.
    pause
    exit /b 1
)

rem Upgrade pip before installing dependencies.
echo.
echo Upgrading pip...
python -m pip install --upgrade pip
if errorlevel 1 (
    echo.
    echo pip upgrade failed.
    pause
    exit /b 1
)

rem Install required packages into the local .venv.
echo.
echo Installing dependencies from requirements.txt...
pip install -r requirements.txt
if errorlevel 1 (
    echo.
    echo Dependency installation failed.
    pause
    exit /b 1
)

rem Launch the application.
echo.
echo Launching Keithley 2400 Panel...
python main.py

rem Keep the terminal open if the app exits with an error.
if errorlevel 1 (
    echo.
    echo Application exited with an error.
    pause
)

endlocal
