@echo off
setlocal
cd /d "%~dp0"
echo Starting SideChat Studio on http://127.0.0.1:8000 ...
python run.py %*
if errorlevel 1 (
    echo.
    echo SideChat exited with an error. Make sure Python 3.11+ and dependencies are installed:
    echo   pip install -e .
    pause
)
