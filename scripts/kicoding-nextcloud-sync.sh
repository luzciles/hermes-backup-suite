#!/bin/bash
# Kicoding-Projekte -> Nextcloud-Sicherheitskopie (stuendlich, systemd-User-Timer)
#   ~/Werkbank/kicoding -> ~/Nextcloud Luzcile/Backup suite/kicoding (zweite Kopie der
#   ICM-Projekte; ~/Werkbank selbst liegt im Nextcloud-Client-Ordner und wird
#   von diesem live synchronisiert — diese Kopie ueberlebt Loeschungen dort).
# Inkrementell via rsync; --delete nur mit Plausibilitaets-Guard.
# Vor dem Sync: Dry-Run-Gegenpruefung — ohne Aenderungen wird uebersprungen.
# Status landet in ~/.kicoding-sync-status.json.
set -euo pipefail

SRC="$HOME/Werkbank/kicoding"
NC="$HOME/Nextcloud Luzcile"
DEST="$NC/Backup suite/kicoding"
LOG="$HOME/.kicoding-sync.log"
STATUS="$HOME/.kicoding-sync-status.json"
START_EPOCH=$(date +%s)

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" | tee -a "$LOG"; }

notify() { notify-send -t 5000 "$1" "$2" 2>/dev/null || true; }

write_status() { # $1 = status (success|error), $2 = detail
    python3 - "$STATUS" "$1" "$2" "$(( $(date +%s) - START_EPOCH ))" <<'PYEOF'
import json, sys
from datetime import datetime
path, status, detail, duration = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
try:
    data = json.load(open(path))
except Exception:
    data = {}
data.update({"status": status, "last_run": datetime.now().isoformat(timespec="minutes"),
             "detail": detail, "duration_seconds": duration})
if status == "success":
    data["last_success"] = data["last_run"]
    data.pop("last_error", None)
else:
    data["last_error"] = detail
json.dump(data, open(path, "w"), indent=2)
PYEOF
}

fail() { log "FEHLER: $1"; notify "Kicoding-Sync Fehler" "$1"; write_status error "$1"; exit 1; }

# Dry-Run-Gegenpruefung: gibt 0 zurueck, wenn rsync etwas uebertragen oder
# loeschen wuerde, 1 wenn alles bereits synchron ist.
needs_sync() {
    local out
    # Dry-Run-Fehler NICHT als "Sync noetig" werten: Block
    # sicherheitshalber ueberspringen, sonst laeuft danach der
    # echte rsync mit --delete.
    out=$(rsync -a --dry-run --info=stats1,stats2 "$@" 2>/dev/null) || {
        log "Dry-Run fehlgeschlagen ($*) — sicherheitshalber uebersprungen"
        return 1
    }
    if echo "$out" | grep -q 'Number of regular files transferred: 0' \
        && echo "$out" | grep -q 'Total transferred file size: 0 bytes' \
        && ! echo "$out" | grep -Eq 'Number of deleted files: [1-9]'; then
        return 1
    fi
    return 0
}

[ -d "$SRC" ] || fail "Quelle fehlt: $SRC"
COUNT=$(find "$SRC/projekte Hermes AGent" -maxdepth 1 -mindepth 1 2>/dev/null | wc -l)
[ "$COUNT" -ge 10 ] || fail "Quelle wirkt leer ($COUNT Projekte), Abbruch"

mkdir -p "$DEST"
if needs_sync --delete "$SRC/" "$DEST/"; then
    log "Kicoding-Sync gestartet"
    rsync -a --delete --progress --info=stats1 "$SRC/" "$DEST/" >> "$LOG" 2>&1 \
        || fail "rsync fehlgeschlagen"
    log "Kicoding-Sync fertig"
    notify "Kicoding-Sync" "Sicherheitskopie aktualisiert"
    write_status success "ICM-Projekte synchronisiert"
else
    log "Keine Aenderungen (gegengeprueft) — uebersprungen"
    write_status success "Keine Aenderungen (gegengeprueft)"
fi