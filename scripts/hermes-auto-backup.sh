#!/bin/bash
# Hermes Automated Hourly Backup with Rotation, Status, and Notifications
# v4 (29.12.2026): zusätzlich System-Backup — hermes-system-DD.MM.YYYY_HH:MM.zip
#   (systemd-Units, dieses Skript, Live-tdai-gateway.yaml, lokale
#   MemoryCore-Patches, Desktop-Entries; eigene Rotation, gleiches MAX_BACKUPS)
#   Schließt die Lücken, die 'hermes backup' (nur ~/.hermes) nicht abdeckt.
# v3 (07.12.2026): zusätzlich WebUI-Backup — hermes-webui-DD.MM.YYYY_HH:MM.zip
#   (~/hermes-webui ohne .git/tests/docs; eigene Rotation, gleiches MAX_BACKUPS)
# v2 (06.12.2026):
#   - Backups-Liste in der Status-JSON wird IMMER aus dem tatsächlichen
#     Inhalt des Nextcloud-Ordners neu aufgebaut (keine veralteten Einträge;
#     das Dashboard kann keine Phantom-Backups mehr anzeigen)
#   - Zip-Integritätsprüfung nach dem Erstellen (Zentralverzeichnis)
#   - Robuste Zählung über find (pipefail-/leere-Ordner-Falle behoben)
#   - Fehlerausgabe von 'hermes backup' landet im Log

set -euo pipefail

# PATH explizit: systemd-User-Service erbt nach Boot kurzzeitig ein PATH ohne
# Hermes-Verzeichnisse -> 'hermes: Kommando nicht gefunden' (Boot-Race, Log 06.12.-14.12.)
export PATH="/home/luzcile/.hermes/hermes-agent/venv/bin:/home/luzcile/.local/bin:$PATH"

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

# --- WebUI-Backup (~/hermes-webui): Quellcode + Konfiguration, ohne .git/tests/docs ---
# git-clone allein reicht nicht: das Arbeitsverzeichnis hat lokale, nicht
# gepushte Änderungen. settings.json/Sessions liegen unter ~/.hermes/webui
# und stecken bereits im Haupt-ZIP. Fehler hier lassen das Haupt-Backup intakt.
WEBUI_ZIP="${BACKUP_DIR}/hermes-webui-${TIMESTAMP}.zip"
WEBUI_TEMP="${BACKUP_DIR}/hermes-webui-temp.zip"
rm -f "$WEBUI_TEMP"
if (cd "$HOME" && zip -r -q "$WEBUI_TEMP" hermes-webui \
    -x 'hermes-webui/.git/*' 'hermes-webui/tests/*' 'hermes-webui/docs/*' 'hermes-webui/~*'); then
    mv "$WEBUI_TEMP" "$WEBUI_ZIP"
    if unzip -l "$WEBUI_ZIP" > /dev/null 2>&1; then
        log "WebUI-Backup erstellt: $(basename "$WEBUI_ZIP") ($(du -sh "$WEBUI_ZIP" | cut -f1))"
    else
        rm -f "$WEBUI_ZIP"
        log "WARNUNG: WebUI-Zip beschädigt, verworfen (Haupt-Backup intakt)"
    fi
else
    rm -f "$WEBUI_TEMP"
    log "WARNUNG: WebUI-Backup fehlgeschlagen (Haupt-Backup intakt)"
fi

# --- System-Backup (Lücken-Schluss für 1:1-Wiederherstellung) ---
# Enthält alles, was 'hermes backup' (nur ~/.hermes) NICHT abdeckt:
# ALLE systemd-User-Units, Home-Skripte, eigene ~/.local/bin-Skripte,
# relevante Configs, Live-tdai-gateway.yaml, die lokalen (uncommitted!)
# MemoryCore-Patches und Desktop-Entries. Fehler hier lassen das Haupt-
# Backup intakt.
SYSTEM_ZIP="${BACKUP_DIR}/hermes-system-${TIMESTAMP}.zip"
SYSTEM_TEMP="${BACKUP_DIR}/hermes-system-temp.zip"
rm -f "$SYSTEM_TEMP"
STAGE_DIR="$HOME/.hermes-system-stage"
find "$STAGE_DIR" -mindepth 1 -delete 2>/dev/null || true
mkdir -p "$STAGE_DIR/systemd-user" "$STAGE_DIR/scripts" "$STAGE_DIR/local-bin" \
         "$STAGE_DIR/configs" "$STAGE_DIR/applications" "$STAGE_DIR/memorycore-local"
cp "$HOME"/.config/systemd/user/*.service "$STAGE_DIR/systemd-user/" 2>/dev/null || true
cp "$HOME"/.config/systemd/user/*.timer "$STAGE_DIR/systemd-user/" 2>/dev/null || true
cp "$HOME/hermes-auto-backup.sh" "$HOME/kicoding-nextcloud-sync.sh" \
   "$HOME/werkbank-nextcloud-sync.sh" \
   "$HOME/hermes-backup-dashboard.py" "$HOME/hermes-backup-launcher.sh" \
   "$HOME/hermes-backup-web.py" "$HOME/ai-security-scan.py" \
   "$HOME/ai-daily-scan.sh" "$STAGE_DIR/scripts/" 2>/dev/null || true
cp "$HOME/.local/bin/camofox_search" "$HOME/.local/bin/corespread-ui-launch" \
   "$HOME/.local/bin/ktquant-m470-start" "$HOME/.local/bin/ktquant-m470-stop" \
   "$HOME/.local/bin/ktquant-switch" "$HOME/.local/bin/ktquant-update" \
   "$STAGE_DIR/local-bin/" 2>/dev/null || true
mkdir -p "$STAGE_DIR/configs/lsfg-vk" "$STAGE_DIR/configs/liquidframes"
cp "$HOME/.config/lsfg-vk/conf.toml" "$STAGE_DIR/configs/lsfg-vk/" 2>/dev/null || true
cp "$HOME/.config/liquidframes/config.toml" "$STAGE_DIR/configs/liquidframes/" 2>/dev/null || true
for pat in unsloth* ktquant* corespread* hermes-backup* strata* liquidframes*; do
    cp "$HOME"/.local/share/applications/$pat "$STAGE_DIR/applications/" 2>/dev/null || true
done
MEMORYCORE_DIR="$HOME/Werkbank/tencentdb-agent-memory/repo/MemoryCore"
if [ -f "$MEMORYCORE_DIR/tdai-gateway.yaml" ]; then
    cp "$MEMORYCORE_DIR/tdai-gateway.yaml" "$STAGE_DIR/tdai-gateway.yaml"
fi
for f in src/adapters/standalone/llm-runner.ts src/config.ts src/core/store/sqlite.ts \
         src/core/tdai-core.ts src/core/tools/conversation-search.ts \
         src/core/tools/conversation-search.test.ts; do
    if [ -f "$MEMORYCORE_DIR/$f" ]; then
        mkdir -p "$STAGE_DIR/memorycore-local/$(dirname "$f")"
        cp "$MEMORYCORE_DIR/$f" "$STAGE_DIR/memorycore-local/$f"
    fi
done
if (cd "$STAGE_DIR" && zip -r -q "$SYSTEM_TEMP" .); then
    mv "$SYSTEM_TEMP" "$SYSTEM_ZIP"
    if unzip -l "$SYSTEM_ZIP" > /dev/null 2>&1; then
        log "System-Backup erstellt: $(basename "$SYSTEM_ZIP") ($(du -sh "$SYSTEM_ZIP" | cut -f1))"
    else
        rm -f "$SYSTEM_ZIP"
        log "WARNUNG: System-Zip beschädigt, verworfen (Haupt-Backup intakt)"
    fi
else
    rm -f "$SYSTEM_TEMP"
    log "WARNUNG: System-Backup fehlgeschlagen (Haupt-Backup intakt)"
fi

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

# WebUI-Rotation: ebenfalls max. MAX_BACKUPS Versionen (eigenes Prefix — der
# CLI-Pruner von 'hermes backup' berührt hermes-webui-*.zip nicht)
WEBUI_COUNT=$(find "$BACKUP_DIR" -maxdepth 1 -type f -name 'hermes-webui-*.zip' 2>/dev/null | wc -l)
if [ "$WEBUI_COUNT" -gt "$MAX_BACKUPS" ]; then
    DELETE_COUNT=$((WEBUI_COUNT - MAX_BACKUPS))
    log "Rotating: deleting $DELETE_COUNT oldest WebUI-Backups"
    OLDEST_WEBUI=$(find "$BACKUP_DIR" -maxdepth 1 -type f -name 'hermes-webui-*.zip' -printf '%T@ %p\n' 2>/dev/null | sort -n | head -n "$DELETE_COUNT" | cut -d' ' -f2- || true)
    while IFS= read -r old_webui; do
        [ -n "$old_webui" ] || continue
        rm -f "$old_webui"
        log "Deleted (WebUI): $(basename "$old_webui")"
    done <<< "$OLDEST_WEBUI"
fi

# System-Rotation: ebenfalls max. MAX_BACKUPS Versionen (eigenes Prefix)
SYSTEM_COUNT=$(find "$BACKUP_DIR" -maxdepth 1 -type f -name 'hermes-system-*.zip' 2>/dev/null | wc -l)
if [ "$SYSTEM_COUNT" -gt "$MAX_BACKUPS" ]; then
    DELETE_COUNT=$((SYSTEM_COUNT - MAX_BACKUPS))
    log "Rotating: deleting $DELETE_COUNT oldest System-Backups"
    OLDEST_SYSTEM=$(find "$BACKUP_DIR" -maxdepth 1 -type f -name 'hermes-system-*.zip' -printf '%T@ %p\n' 2>/dev/null | sort -n | head -n "$DELETE_COUNT" | cut -d' ' -f2- || true)
    while IFS= read -r old_system; do
        [ -n "$old_system" ] || continue
        rm -f "$old_system"
        log "Deleted (System): $(basename "$old_system")"
    done <<< "$OLDEST_SYSTEM"
fi

update_status "success" "$SIZE"

FINAL_COUNT=$(count_backups)
log "Backup completed successfully. Backups auf Platte: $FINAL_COUNT"