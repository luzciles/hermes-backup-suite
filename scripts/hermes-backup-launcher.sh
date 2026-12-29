#!/usr/bin/env bash
# Hermes Backup Dashboard — idempotenter Launcher (Startmenü-Eintrag)
# Startet den Web-Server (127.0.0.1:8789) nur, falls er nicht schon läuft,
# und öffnet dann den Browser. Der Server überlebt das Schließen des
# Browser-Fensters und läuft bis zur nächsten Anmeldung / Neustarts.
set -u

PORT=8789
URL="http://127.0.0.1:${PORT}/"
# Die Backup Suite ersetzt die alte Web-UI auf demselben Port.
SERVER="$HOME/Werkbank/hermes-backup-suite/scripts/backup-suite.py"
LOG="$HOME/.backup-suite.log"

ping() { curl -sf -o /dev/null --max-time 2 "http://127.0.0.1:${PORT}/api/ping"; }

if ! ping; then
    if [ ! -f "$SERVER" ]; then
        notify-send "Hermes Backup Dashboard" "Server-Script fehlt: $SERVER" 2>/dev/null || true
        exit 1
    fi
    setsid nohup python3 "$SERVER" >>"$LOG" 2>&1 &
    # Warten bis der Server antwortet (max. ~5 s)
    for _ in $(seq 1 10); do
        ping && break
        sleep 0.5
    done
fi

if ! ping; then
    notify-send "Hermes Backup Dashboard" "Web-Server ließ sich nicht starten — siehe $LOG" 2>/dev/null || true
    exit 1
fi

xdg-open "$URL"