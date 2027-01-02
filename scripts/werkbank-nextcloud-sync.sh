#!/bin/bash
# Werkbank + Amethyst -> Nextcloud-Sync (stuendlich, systemd-User-Timer)
#   ~/Werkbank liegt seit 29.12.2026 DIREKT im Nextcloud-Sync-Ordner
#   (~/Nextcloud Luzcile/Backup suite/Werkbank, ~/Werkbank ist ein Symlink) und wird
#   vom Nextcloud-Client selbst synchronisiert — hier nicht mehr noetig.
#   1) Amethyst-Metadaten (Config + Share + Flatpak-Daten, ohne Cache)
#      -> ~/Nextcloud Luzcile/Backup suite/amethyst/
#   2) ~/Games/Amethyst (189 GB, ohne downloads/-Archive) -> ~/Nextcloud Luzcile/Backup suite/amethyst/games/
#   3) Prism Launcher (Instanzen) -> ~/Nextcloud Luzcile/Backup suite/prism-launcher/
#   4) Mailcraft (Konto-Dateien) -> ~/Nextcloud Luzcile/Backup suite/mailcraft/
#   5) Steam-Userdata (ohne --delete) -> ~/Nextcloud Luzcile/Backup suite/steam/
#   6) Obsidian-Vault -> ~/Nextcloud Luzcile/Backup suite/obsidian-vault/
#   7) Flatpak-Daten aller Apps (ohne cache/) -> ~/Nextcloud Luzcile/Backup suite/flatpak-data/
#   8) ~/Dokumente (ohne MailCraft Files, eigenes Ziel) -> ~/Nextcloud Luzcile/Backup suite/dokumente/
#   9) ~/.config (ohne Cache, ohne --delete) -> ~/Nextcloud Luzcile/Backup suite/config/
#  10) Persönliche Ordner: Schreibtisch, Downloads, Musik, Bilder, Videos
#     -> ~/Nextcloud Luzcile/Backup suite/{desktop,downloads,musik,bilder,videos}/
#     (Nextcloud Zam ist ein eigener Nextcloud-Client-Ordner — synchronisiert
#     sich selbst; Persönlicher Ordner existiert nicht.)
# Inkrementell via rsync; --delete nur mit Quell-Guard (sync_block:
# fehlende/leere Quelle bricht den Block ab, bevor rsync laeuft).
# Vor jedem Block: Dry-Run-Gegenpruefung — ohne Aenderungen wird uebersprungen.
# Status landet in ~/.werkbank-sync-status.json (Dashboard-Quelle).
set -euo pipefail

NC="$HOME/Nextcloud Luzcile"
NCS="$NC/Backup suite"
LOG="$HOME/.werkbank-sync.log"
STATUS="$HOME/.werkbank-sync-status.json"
START_EPOCH=$(date +%s)
SKIPPED=0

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
data.pop("phase", None)
data.pop("started_at", None)
if status == "success":
    data["last_success"] = data["last_run"]
    data.pop("last_error", None)
else:
    data["last_error"] = detail
json.dump(data, open(path, "w"), indent=2)
PYEOF
}

set_phase() { # $1 = aktuelle Phase (Dashboard zeigt sie als "laeuft gerade")
    python3 - "$STATUS" "$1" <<'PYEOF'
import json, sys
from datetime import datetime
path, phase = sys.argv[1], sys.argv[2]
try:
    data = json.load(open(path))
except Exception:
    data = {}
data.update({"status": "running", "started_at": datetime.now().isoformat(timespec="seconds"),
             "phase": phase})
json.dump(data, open(path, "w"), indent=2)
PYEOF
}

fail() { log "FEHLER: $1"; notify "Nextcloud-Sync Fehler" "$1"; write_status error "$1"; exit 1; }

# Dry-Run-Gegenpruefung: gibt 0 zurueck, wenn rsync etwas uebertragen oder
# loeschen wuerde, 1 wenn alles bereits synchron ist.
# (stats2 liefert die Detailzeilen "Number of regular files transferred"
# und "Total transferred file size" — stats1 allein nicht.)
needs_sync() {
    local out
    # Dry-Run-Fehler (z. B. Quelle fehlt) NICHT als "Sync noetig"
    # werten: Block sicherheitshalber ueberspringen, sonst laeuft
    # danach der echte rsync mit --delete.
    out=$(rsync -a --dry-run --info=stats1,stats2 "$@" 2>/dev/null) || {
        log "Dry-Run fehlgeschlagen ($*) — Block sicherheitshalber uebersprungen"
        return 1
    }
    if echo "$out" | grep -q 'Number of regular files transferred: 0' \
        && echo "$out" | grep -q 'Total transferred file size: 0 bytes' \
        && ! echo "$out" | grep -Eq 'Number of deleted files: [1-9]'; then
        return 1
    fi
    return 0
}

# Block ausfuehren oder ueberspringen: $1 = KEY, $2 = Phase/Name, Rest = rsync-Argumente
# SYNC_ONLY="key1,key2" (Komma-Liste): nur diese Bloecke ausfuehren (manuelles Backup).
# Sonst gilt die Backup-Config ~/.backup-suite-config.txt (key|stunde|aktiv):
# aktiv=0 -> ueberspringen; stunde gesetzt und != aktuelle Stunde -> ueberspringen.
sync_block() {
    local key="$1"; shift
    local name="$1"; shift
    if [ -n "${SYNC_ONLY:-}" ] && ! echo ",$SYNC_ONLY," | grep -q ",$key,"; then
        log "$name: nicht in SYNC_ONLY ($SYNC_ONLY) — uebersprungen"
        return 0
    fi
    if [ -z "${SYNC_ONLY:-}" ] && [ -f "$HOME/.backup-suite-config.txt" ]; then
        local line hour active
        line=$(grep "^$key|" "$HOME/.backup-suite-config.txt" 2>/dev/null | head -1 || true)
        if [ -n "$line" ]; then
            hour=$(echo "$line" | cut -d'|' -f2)
            active=$(echo "$line" | cut -d'|' -f3)
            if [ "$active" = "0" ]; then
                log "$name: Backup deaktiviert — uebersprungen"; return 0
            fi
            if [ -n "$hour" ] && [ "$(date +%H)" != "$(printf '%02d' "$hour")" ]; then
                log "$name: Backup-Zeit ${hour} Uhr (jetzt $(date +%H) Uhr) — uebersprungen"; return 0
            fi
        fi
    fi
    # --delete-Guard: fehlende/leere Quelle darf das Ziel nicht
    # loeschen. Quelle = vorletztes rsync-Argument (nach dem Shift).
    if [[ " $* " == *" --delete "* ]]; then
        local src="${@: -2:1}"
        if [ ! -d "$src" ] || [ -z "$(ls -A "$src" 2>/dev/null)" ]; then
            fail "$name: Quelle fehlt oder leer ($src) — --delete abgebrochen"
        fi
    fi
    if needs_sync "$@"; then
        set_phase "$name"
        log "$name gestartet"
        rsync -a --progress --info=stats1 "$@" >> "$LOG" 2>&1 || fail "$name fehlgeschlagen"
    else
        log "$name: keine Aenderungen (gegengeprueft) — uebersprungen"
        SKIPPED=$((SKIPPED+1))
    fi
}

[ -d "$HOME/Werkbank" ] || fail "Werkbank fehlt: $HOME/Werkbank"
COUNT=$(find "$HOME/Werkbank/kicoding/projekte Hermes AGent" -maxdepth 1 -mindepth 1 2>/dev/null | wc -l)
[ "$COUNT" -ge 10 ] || fail "Quelle wirkt leer ($COUNT Eintraege), Abbruch"

mkdir -p "$NCS/amethyst/config" "$NCS/amethyst/share" "$NCS/amethyst/flatpak-data"
sync_block "amethyst-config" "Amethyst-Config" --delete "$HOME/.config/AmethystModManager/" "$NCS/amethyst/config/"
sync_block "amethyst-share" "Amethyst-Share" --delete "$HOME/.local/share/AmethystModManager/" "$NCS/amethyst/share/"
sync_block "amethyst-flatpak" "Amethyst-Flatpak-Daten" --delete --exclude 'cache/' \
    "$HOME/.var/app/io.github.Amethyst.ModManager/data/" "$NCS/amethyst/flatpak-data/"

mkdir -p "$NCS/amethyst/games"
sync_block "games" "Games" --delete "$HOME/Games/Amethyst/" "$NCS/amethyst/games/"

if [ -d "$HOME/.var/app/org.prismlauncher.PrismLauncher/data" ]; then
    mkdir -p "$NCS/prism-launcher/data"
    sync_block "prism" "Prism-Launcher" --delete \
        "$HOME/.var/app/org.prismlauncher.PrismLauncher/data/" "$NCS/prism-launcher/data/"
fi

if [ -d "$HOME/Dokumente/MailCraft Files" ]; then
    mkdir -p "$NCS/mailcraft/files"
    sync_block "mailcraft-files" "Mailcraft-Dateien" --delete \
        "$HOME/Dokumente/MailCraft Files/" "$NCS/mailcraft/files/"
fi

if [ -d "$HOME/.local/share/mailcraft" ]; then
    mkdir -p "$NCS/mailcraft/share"
    sync_block "mailcraft-share" "Mailcraft-Share" --delete \
        "$HOME/.local/share/mailcraft/" "$NCS/mailcraft/share/"
fi

if [ -d "$HOME/.local/share/Steam/userdata" ]; then
    mkdir -p "$NCS/steam/userdata"
    sync_block "steam" "Steam-Userdata" "$HOME/.local/share/Steam/userdata/" "$NCS/steam/userdata/"
fi

if [ -d "$HOME/Dokumente/obsidian/Torbens-Vault" ]; then
    mkdir -p "$NCS/obsidian-vault"
    sync_block "obsidian-vault" "Obsidian-Vault" --delete \
        "$HOME/Dokumente/obsidian/Torbens-Vault/" "$NCS/obsidian-vault/"
fi

if [ -d "$HOME/.var/app" ]; then
    mkdir -p "$NCS/flatpak-data"
    sync_block "flatpak-data" "Flatpak-Daten" --delete --exclude '*/cache/' \
        --exclude 'org.prismlauncher.PrismLauncher/' \
        --exclude 'io.github.Amethyst.ModManager/' \
        "$HOME/.var/app/" "$NCS/flatpak-data/"
fi

if [ -d "$HOME/Dokumente" ] && [ -n "$(ls -A "$HOME/Dokumente" 2>/dev/null)" ]; then
    mkdir -p "$NCS/dokumente"
    sync_block "dokumente" "Dokumente" --delete --exclude 'MailCraft Files/' \
        "$HOME/Dokumente/" "$NCS/dokumente/"
fi

if [ -d "$HOME/.config" ]; then
    mkdir -p "$NCS/config"
    sync_block "config" "Config" --exclude '*/cache/' --exclude '*/Cache/' --exclude '*/Code Cache/' \
        --exclude 'AmethystModManager/' "$HOME/.config/" "$NCS/config/"
fi

if [ -d "$HOME/AppImages" ] && [ -n "$(ls -A "$HOME/AppImages" 2>/dev/null)" ]; then
    mkdir -p "$NCS/appimages"
    sync_block "appimages" "AppImages" --delete "$HOME/AppImages/" "$NCS/appimages/"
fi

if [ -d "$HOME/Schreibtisch" ]; then
    mkdir -p "$NCS/desktop"
    sync_block "desktop" "Schreibtisch" --delete "$HOME/Schreibtisch/" "$NCS/desktop/"
fi

if [ -d "$HOME/Downloads" ]; then
    mkdir -p "$NCS/downloads"
    sync_block "downloads" "Downloads" --delete "$HOME/Downloads/" "$NCS/downloads/"
fi

if [ -d "$HOME/Musik" ]; then
    mkdir -p "$NCS/musik"
    sync_block "musik" "Musik" --delete "$HOME/Musik/" "$NCS/musik/"
fi

if [ -d "$HOME/Bilder" ]; then
    mkdir -p "$NCS/bilder"
    sync_block "bilder" "Bilder" --delete "$HOME/Bilder/" "$NCS/bilder/"
fi

if [ -d "$HOME/Videos" ]; then
    mkdir -p "$NCS/videos"
    sync_block "videos" "Videos" --delete "$HOME/Videos/" "$NCS/videos/"
fi

if [ "$SKIPPED" -gt 0 ]; then
    log "Sync fertig ($SKIPPED Bloecke unveraendert uebersprungen)"
    notify "Nextcloud-Sync" "Sync fertig ($SKIPPED Bloecke unveraendert)"
else
    log "Sync fertig"
    notify "Nextcloud-Sync" "Sync erfolgreich abgeschlossen"
fi
write_status success "Amethyst + Prism + Mailcraft + Steam + Obsidian-Vault + Flatpak-Daten + Dokumente + Config + AppImages + Schreibtisch + Downloads + Musik + Bilder + Videos synchronisiert ($SKIPPED Bloecke unveraendert, Werkbank + Nextcloud Zam via Nextcloud-Client)"