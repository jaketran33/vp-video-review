#!/bin/bash
# One-time setup so voice notes turn into typed notes by themselves (Whisper speech-to-text, runs on this computer).
cd "$(dirname "$0")"
echo "Setting up automatic voice notes for VP Video Review. This takes a few minutes, once."
if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 is not installed. macOS will offer to install the Command Line Tools: click Install, then double-click this file again."
  xcode-select --install; read -p "Press Return to close"; exit 1
fi
fail() { echo; echo "Setup didn't finish. The message above says why. An AI assistant like Claude can help if you paste it in."; read -p "Press Return to close"; exit 1; }
python3 -m venv .venv || fail
.venv/bin/python -m pip install --upgrade pip || fail
.venv/bin/python -m pip install --upgrade faster-whisper || fail
echo "Downloading the speech model (about 500 MB, one time)..."
.venv/bin/python -c "from faster_whisper import WhisperModel; WhisperModel('small.en', device='cpu', compute_type='int8'); print('Model ready.')" || fail
echo
echo "Done. Close VP Video Review if it is open, then open it again."
read -p "Press Return to close"
