#!/bin/bash
# Zweitkopie der hermes-Backups auf der zweiten Platte (stuendlich).
# Quelle: ~/Nextcloud Luzcile/Backup suite/hermes/ (hermes-*, hermes-webui-*, hermes-system-*)
# Ziel:   /mnt/e4f4576e-7971-4839-967b-2fb43796dfb5/hermes-backup/
# Schutz, falls der Nextcloud-Server ausfaellt. Nicht gemountet -> stiller Abbruch.
# Aenderungspruefung: nur spiegeln, wenn ein neues Backup-ZIP seit dem
# letzten Lauf existiert (Marker-Datei). Status in ~/.hermes-zip-mirror-status.json.
set -euo pipefail

SRC="$HOME/Nextcloud Luzcile/Backup suite/hermes"
DST="/mnt/e4f4576e-7971-4839-967b-2fb43796dfb5/hermes-backup"
LOG="$HOME/.hermes-zip-mirror.log"
STATUS="$HOME/.hermes-zip-mirror-status.json"
MARKER="$HOME/.hermes-zip-mirror-last-run"
START_EPOCH=$(date +%s)

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" | tee -a "$LOG"; }

notify() { notify-send -t 5000 "$1" "$2" 2>/dev/null || true; }

write_status() { # $1 = status (running|success|error), $2 = detail
    python3 - "$STATUS" "$1" "$2" "$(( $(date +%s) - START_EPOCH ))" <<'PYEOF'
import json, sys
from datetime import datetime
path, status, detail, duration = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
try:
    data = json.load(open(path))
except Exception:
    data = {}
data.update({"last_run": datetime.now().isoformat(timespec="minutes"), "detail": detail})
if status == "running":
    data.update({"status": "running", "started_at": datetime.now().isoformat(timespec="seconds"),
                 "phase": "Spiegelung"})
elif status == "success":
    data.update({"status": "success", "last_success": data["last_run"],
                 "duration_seconds": duration})
    data.pop("last_error", None)
    data.pop("phase", None)
    data.pop("started_at", None)
else:
    data.update({"status": "error", "last_error": detail})
json.dump(data, open(path, "w"), indent=2)
PYEOF
}

if ! mountpoint -q "$(dirname "$DST")"; then
    log "Zweite Platte nicht gemountet — Spiegelung uebersprungen"
    exit 0
fi
[ -d "$SRC" ] || { log "FEHLER: Quelle fehlt: $SRC"; write_status error "Quelle fehlt"; exit 1; }
# --delete-Guard: ohne ein einziges hermes-*.zip darf die Zweitkopie
# nicht geleert werden (z. B. Marker geloescht + Quelle leer).
ls "$SRC"/hermes-*.zip >/dev/null 2>&1 || {
    log "FEHLER: keine hermes-*.zip in Quelle — Spiegelung abgebrochen"
    write_status error "Keine hermes-*.zip in Quelle"; exit 1
}

if [ -f "$MARKER" ] && [ -z "$(find "$SRC" -maxdepth 1 -type f -name 'hermes-*.zip' -newer "$MARKER" -print -quit 2>/dev/null)" ]; then
    log "Keine neuen Backups seit letzter Spiegelung — uebersprungen"
    exit 0
fi

mkdir -p "$DST"
write_status running "Spiegelung"
log "Spiegelung gestartet"
notify "Zweitkopie" "Spiegelung auf die zweite Platte gestartet"
if ! rsync -a --delete --progress --info=stats1 "$SRC/" "$DST/" >> "$LOG" 2>&1; then
    log "FEHLER: Spiegelung fehlgeschlagen"
    notify "Zweitkopie Fehler" "Spiegelung fehlgeschlagen"
    write_status error "Spiegelung fehlgeschlagen"
    exit 1
fi
touch "$MARKER"
write_status success "Spiegelung abgeschlossen"
notify "Zweitkopie" "Spiegelung abgeschlossen"
log "Spiegelung fertig"