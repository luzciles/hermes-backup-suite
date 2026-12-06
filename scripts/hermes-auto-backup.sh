#!/bin/bash
# Hermes Automated Hourly Backup with Rotation, Status, and Notifications
# v2 (06.12.2026):
#   - Backups-Liste in der Status-JSON wird IMMER aus dem tatsächlichen
#     Inhalt des Nextcloud-Ordners neu aufgebaut (keine veralteten Einträge;
#     das Dashboard kann keine Phantom-Backups mehr anzeigen)
#   - Zip-Integritätsprüfung nach dem Erstellen (Zentralverzeichnis)
#   - Robuste Zählung über find (pipefail-/leere-Ordner-Falle behoben)
#   - Fehlerausgabe von 'hermes backup' landet im Log

set -euo pipefail

BACKUP_DIR="/home/luzcile/Nextcloud Luzcile/hermes"
MAX_BACKUPS=14
STATUS_FILE="$HOME/.hermes-backup-status.json"
TIMESTAMP=$(date +"%d.%m.%Y_%H:%M")
BACKUP_FILE="${BACKUP_DIR}/hermes-backup-${TIMESTAMP}.zip"
LOG_FILE="$HOME/.hermes-backup-cron.log"

# Notification function (desktop notification)
notify() {
    local title="$1"
    local message="$2"
    notify-send -t 5000 "$title" "$message" 2>/dev/null || true
}

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" | tee -a "$LOG_FILE"
}

# Anzahl der Backup-Zips, die TATSÄCHLICH auf der Platte liegen
count_backups() {
    find "$BACKUP_DIR" -maxdepth 1 -type f -name 'hermes-backup-*.zip' 2>/dev/null | wc -l
}

# Backups-Liste strikt aus dem Platteninhalt bauen (neueste zuerst, max. MAX_BACKUPS)
build_backups_json() {
    BACKUP_DIR="$BACKUP_DIR" MAX_BACKUPS="$MAX_BACKUPS" python3 - <<'PYEOF'
import os, json
from datetime import datetime

backup_dir = os.environ["BACKUP_DIR"]
max_backups = int(os.environ["MAX_BACKUPS"])

items = []
try:
    names = os.listdir(backup_dir)
except OSError:
    names = []

for name in names:
    if not (name.startswith("hermes-backup-") and name.endswith(".zip")):
        continue
    path = os.path.join(backup_dir, name)
    try:
        st = os.stat(path)
    except OSError:
        continue
    items.append({
        "file": path,
        "timestamp": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="minutes"),
        "size": f"{st.st_size / 1024 / 1024:.0f}M",
    })

items.sort(key=lambda b: b["timestamp"], reverse=True)
print(json.dumps(items[:max_backups]))
PYEOF
}

# Einzelnes Feld aus der bestehenden Status-JSON lesen (oder "null")
status_field() {
    python3 -c "import json;print(json.dumps(json.load(open('$STATUS_FILE')).get('$1')))" 2>/dev/null || echo "null"
}

# Update status JSON — Backups-Liste immer aus der Platte (Gegenprüfung)
update_status() {
    local status="$1"
    local detail="$2"
    local backups_json last_success last_error last_backup

    backups_json=$(build_backups_json)
    last_success=$(status_field last_success)
    last_error=$(status_field last_error)
    last_backup=$(status_field last_backup)

    if [ "$status" = "running" ]; then
        cat > "$STATUS_FILE" <<EOF
{
  "status": "running",
  "started_at": "$(date -Iseconds)",
  "last_backup": $last_backup,
  "last_success": $last_success,
  "last_error": $last_error,
  "backups": $backups_json
}
EOF
        notify "Hermes Backup" "Backup gestartet: hermes-backup-${TIMESTAMP}.zip"
    elif [ "$status" = "success" ]; then
        cat > "$STATUS_FILE" <<EOF
{
  "status": "success",
  "completed_at": "$(date -Iseconds)",
  "last_backup": "$BACKUP_FILE",
  "last_success": "$(date -Iseconds)",
  "last_error": null,
  "backups": $backups_json
}
EOF
        notify "Hermes Backup" "Backup erfolgreich: hermes-backup-${TIMESTAMP}.zip ($detail)"
    elif [ "$status" = "error" ]; then
        cat > "$STATUS_FILE" <<EOF
{
  "status": "error",
  "completed_at": "$(date -Iseconds)",
  "last_backup": $last_backup,
  "last_success": $last_success,
  "last_error": "$detail",
  "backups": $backups_json
}
EOF
        notify "Hermes Backup Fehler" "Backup fehlgeschlagen: $detail"
    fi
}

# Start backup
update_status "running" ""
log "Starting backup: hermes-backup-${TIMESTAMP}.zip"

# Create full backup directly to Nextcloud sync directory
mkdir -p "$BACKUP_DIR"
TEMP_BACKUP="${BACKUP_DIR}/hermes-backup-temp.zip"
rm -f "$TEMP_BACKUP"
# --keep explizit: der CLI-Default ist 3 (hermes_cli/subcommands/backup.py) und
# würde sonst nach jedem Lauf auf 3 ZIPs kürzen — MAX_BACKUPS (14) gilt so wirklich.
if ! hermes backup --keep "$MAX_BACKUPS" -o "$TEMP_BACKUP" >> "$LOG_FILE" 2>&1; then
    update_status "error" "hermes backup command failed"
    log "ERROR: hermes backup command failed"
    exit 1
fi

if [ ! -f "$TEMP_BACKUP" ]; then
    update_status "error" "Backup file not created"
    log "ERROR: Backup file not created"
    exit 1
fi

# Rename to desired format
mv "$TEMP_BACKUP" "$BACKUP_FILE"

# Gegenprüfung: Datei vorhanden, nicht leer, Zip intakt (Zentralverzeichnis)
if [ ! -s "$BACKUP_FILE" ]; then
    update_status "error" "Backup file empty after creation"
    log "ERROR: Backup file empty: $(basename "$BACKUP_FILE")"
    exit 1
fi
if ! unzip -l "$BACKUP_FILE" > /dev/null 2>&1; then
    update_status "error" "Backup zip corrupted (integrity check failed)"
    log "ERROR: Corrupt zip: $(basename "$BACKUP_FILE")"
    notify "Hermes Backup Fehler" "Zip beschädigt: $(basename "$BACKUP_FILE")"
    exit 1
fi

SIZE=$(du -sh "$BACKUP_FILE" | cut -f1)
log "Backup created: $(basename "$BACKUP_FILE") ($SIZE)"

# Rotate: keep only newest MAX_BACKUPS versions (echter Platteninhalt, pfadsicher)
BACKUP_COUNT=$(count_backups)
if [ "$BACKUP_COUNT" -gt "$MAX_BACKUPS" ]; then
    DELETE_COUNT=$((BACKUP_COUNT - MAX_BACKUPS))
    log "Rotating: deleting $DELETE_COUNT oldest backups"
    OLDEST=$(find "$BACKUP_DIR" -maxdepth 1 -type f -name 'hermes-backup-*.zip' -printf '%T@ %p\n' 2>/dev/null | sort -n | head -n "$DELETE_COUNT" | cut -d' ' -f2- || true)
    while IFS= read -r old_backup; do
        [ -n "$old_backup" ] || continue
        rm -f "$old_backup"
        log "Deleted: $(basename "$old_backup")"
    done <<< "$OLDEST"
fi

update_status "success" "$SIZE"

FINAL_COUNT=$(count_backups)
log "Backup completed successfully. Backups auf Platte: $FINAL_COUNT"