@echo off
title SubSync Analyzer
cd /d "%~dp0"

python -c "import PyQt6" >nul 2>&1
if not errorlevel 1 goto launch

python -m pip install PyQt6 --user >nul 2>&1
python -c "import PyQt6" >nul 2>&1
if not errorlevel 1 goto launch

echo PyQt6 could not be installed.
echo Run manually: python -m pip install PyQt6 --user
pause
exit /b

:launch
python gui_app.py > gui_log.txt 2>&1
if errorlevel 1 (
    echo.
    echo ERROR: gui_app.py failed to start.
    echo Check gui_log.txt in this folder for details.
    pause
)