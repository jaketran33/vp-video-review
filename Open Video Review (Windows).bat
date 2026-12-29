@echo off
title VP Video Review
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 review.py
  goto end
)
python --version >nul 2>nul
if %errorlevel%==0 (
  python review.py
  goto end
)
echo Python is not installed yet.
echo Install it from https://www.python.org/downloads/ (tick "Add python.exe to PATH"),
echo or open PowerShell and run:  winget install -e --id Python.Python.3.12
echo Then double-click this file again.
:end
pause
