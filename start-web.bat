@echo off
set "PHP_DIR=%LOCALAPPDATA%\Microsoft\WinGet\Packages\PHP.PHP.8.3_Microsoft.Winget.Source_8wekyb3d8bbwe"
set "PATH=%PHP_DIR%;%PATH%"
cd /d "%~dp0web"
echo Starting PHP server at http://127.0.0.1:8000
echo Press Ctrl+C to stop.
php -S 127.0.0.1:8000
