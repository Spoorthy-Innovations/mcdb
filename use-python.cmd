@echo off
REM Puts this project's venv first on PATH so python works in this window.
set "PATH=%~dp0myenv\Scripts;%PATH%"
echo venv activated for this window. Now you can run:
echo   python main.py --part ATmega328P --json
cmd /k
