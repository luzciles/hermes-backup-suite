#!/bin/bash
# Werkbank + Amethyst -> Nextcloud-Sync (taeglich 02:00, systemd-User-Timer)
#   1) ~/Werkbank -> ~/Nextcloud Luzcile/Werkbank
#      (ohne Mods/ = 509 GB Spiel-Mods, neu ladbar; ohne .venv/node_modules/.esphome)
#   2) Amethyst-Metadaten (Config + Share + Flatpak-Daten, ohne Cache)
#      -> ~/Nextcloud Luzcile/amethyst/
#      (~/Games/Amethyst = 432 GB Spielinstallationen, kommen ueber Steam zurueck)
# Inkrementell via rsync; --delete nur mit Plausibilitaets-Guard.
# Status landet in ~/.werkbank-sync-status.json (Dashboard-Quelle).
set -euo pipefail

NC="$HOME/Nextcloud Luzcile"
LOG="$HOME/.werkbank-sync.log"
STATUS="$HOME/.werkbank-sync-status.json"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" | tee -a "$LOG"; }

write_status() { # $1 = status (success|error), $2 = detail
    python3 - "$STATUS" "$1" "$2" <<'PYEOF'
import json, sys
from datetime import datetime
path, status, detail = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    data = json.load(open(path))
except Exception:
    data = {}
data.update({"status": status, "last_run": datetime.now().isoformat(timespec="minutes"),
             "detail": detail})
if status == "success":
    data["last_success"] = data["last_run"]
    data.pop("last_error", None)
else:
    data["last_error"] = detail
json.dump(data, open(path, "w"), indent=2)
PYEOF
}

fail() { log "FEHLER: $1"; write_status error "$1"; exit 1; }

[ -d "$HOME/Werkbank" ] || fail "Werkbank fehlt: $HOME/Werkbank"
COUNT=$(find "$HOME/Werkbank/kicoding/projekte Hermes AGent" -maxdepth 1 -mindepth 1 2>/dev/null | wc -l)
[ "$COUNT" -ge 10 ] || fail "Quelle wirkt leer ($COUNT Eintraege), Abbruch"

log "Werkbank-Sync gestartet"
rsync -a --delete \
    --exclude 'Mods/' --exclude '*/.venv/' --exclude '*/node_modules/' \
    --exclude '*/.esphome/' --exclude '*/.cache/' --exclude '*/__pycache__/' \
    --info=stats1 "$HOME/Werkbank/" "$NC/Werkbank/" >> "$LOG" 2>&1 \
    || fail "Werkbank-Sync fehlgeschlagen"

log "Amethyst-Sync gestartet"
mkdir -p "$NC/amethyst/config" "$NC/amethyst/share" "$NC/amethyst/flatpak-data"
rsync -a --delete --info=stats1 "$HOME/.config/AmethystModManager/" "$NC/amethyst/config/" >> "$LOG" 2>&1 \
    || fail "Amethyst-Config-Sync fehlgeschlagen"
rsync -a --delete --info=stats1 "$HOME/.local/share/AmethystModManager/" "$NC/amethyst/share/" >> "$LOG" 2>&1 \
    || fail "Amethyst-Share-Sync fehlgeschlagen"
rsync -a --delete --exclude 'cache/' --info=stats1 \
    "$HOME/.var/app/io.github.Amethyst.ModManager/data/" "$NC/amethyst/flatpak-data/" >> "$LOG" 2>&1 \
    || fail "Amethyst-Flatpak-Sync fehlgeschlagen"

log "Sync fertig"
write_status success "Werkbank + Amethyst synchronisiert"