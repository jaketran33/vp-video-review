#!/bin/bash
# VP Video Review for Mac. Double-click to start. First time: right-click > Open if macOS warns.
cd "$(dirname "$0")"
if command -v python3 >/dev/null 2>&1; then
  python3 review.py
else
  echo "Python 3 is not installed. macOS will offer to install the Command Line Tools: click Install, then double-click this file again."
  xcode-select --install
  read -p "Press Return to close"
fi
