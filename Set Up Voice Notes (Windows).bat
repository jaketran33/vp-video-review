@echo off
title VP Video Review: set up voice notes
cd /d "%~dp0"
echo Setting up automatic voice notes for VP Video Review. This takes a few minutes, once.
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
  python --version >nul 2>nul && set "PY=python"
)
if not defined PY (
  echo Python is not installed yet.
  echo Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH", then double-click this file again.
  goto end
)
%PY% -m venv .venv || goto fail
".venv\Scripts\python.exe" -m pip install --upgrade pip || goto fail
".venv\Scripts\python.exe" -m pip install --upgrade faster-whisper || goto fail
echo Downloading the speech model, about 500 MB, one time...
".venv\Scripts\python.exe" -c "from faster_whisper import WhisperModel; WhisperModel('small.en', device='cpu', compute_type='int8'); print('Model ready.')" || goto fail
echo.
echo Done. Close VP Video Review if it is open, then open it again.
goto end
:fail
echo.
echo Setup didn't finish. The message above says why. An AI assistant like Claude can help if you paste it in.
:end
pause
