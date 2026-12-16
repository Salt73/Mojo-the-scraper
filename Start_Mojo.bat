@echo off
setlocal
title MOJO the Scraper - One-Click Launcher
cd /d "%~dp0"

echo ==================================================
echo   MOJO the Scraper - Villainously Simple Web App
echo   One-Click Setup ^& Browser Launcher
echo ==================================================
echo.

where py >nul 2>nul
if %errorlevel%==0 (
    set "PY_CMD=py -3"
) else (
    where python >nul 2>nul
    if %errorlevel%==0 (
        set "PY_CMD=python"
    ) else (
        echo [!] Python 3.10+ was not found on this computer.
        echo Please install Python from https://www.python.org/downloads/ ^(tick "Add python.exe to PATH"^)
        echo then double-click Start_Mojo.bat again!
        pause
        exit /b 1
    )
)

if not exist "venv\Scripts\python.exe" (
    echo [1/2] Building MOJO's secret lair ^(first time only^)...
    %PY_CMD% -m venv venv
    if errorlevel 1 ( pause & exit /b 1 )
)

echo [2/2] Checking MOJO's tools ^(requirements.txt^)...
"venv\Scripts\python.exe" -c "import streamlit, pandas, bs4, plotly, html5lib" >nul 2>nul
if errorlevel 1 (
    "venv\Scripts\python.exe" -m pip install --quiet --upgrade pip
    "venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 ( pause & exit /b 1 )
)

echo.
echo Summoning MOJO in your browser at http://localhost:8501 ...
echo ^(Keep this window open while scraping; close it to stop MOJO.^)
"venv\Scripts\streamlit.exe" run mojo.py --server.port 8501 --browser.gatherUsageStats false
pause
