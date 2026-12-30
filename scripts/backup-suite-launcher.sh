#!/bin/bash
# Backup-Suite-Launcher: startet die App nur wenn sie nicht laeuft, oeffnet den Browser.
# Die App ist eigenstaendig (Python, nur Standardbibliothek) und braucht kein Hermes.
set -euo pipefail

PORT=8789
URL="http://127.0.0.1:$PORT/"

if ! python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:$PORT/api/ping', timeout=2)" >/dev/null 2>&1; then
    if command -v systemctl >/dev/null 2>&1; then
        systemctl --user start backup-suite.service || true
    else
        nohup python3 "$HOME/Werkbank/hermes-backup-suite/scripts/backup-suite.py" \
            >> "$HOME/.backup-suite.log" 2>&1 &
    fi
    # Bis die App antwortet warten (max. ~10 s), dann Browser oeffnen.
    for _ in $(seq 1 20); do
        python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:$PORT/api/ping', timeout=2)" >/dev/null 2>&1 && break
        sleep 0.5
    done
fi

xdg-open "$URL" >/dev/null 2>&1 || true