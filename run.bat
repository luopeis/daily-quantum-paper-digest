@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo.
echo ========================================
echo   Quantum Paper Daily Digest - Web App
echo   Opening http://localhost:5050
echo ========================================
echo.
set PYTHONIOENCODING=utf-8
python web_app.py
pause
