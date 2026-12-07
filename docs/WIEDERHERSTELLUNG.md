# Hermes Vollständige Wiederherstellung nach PC-Ausfall

**Letzte Aktualisierung:** 06.12.2026
**Standort:** `/home/luzcile/Nextcloud Luzcile/hermes/` (auf Nextcloud verfügbar)

---

## Übersicht

Diese Anleitung beschreibt die vollständige Wiederherstellung von Hermes und allen Komponenten nach einem kompletten PC-Ausfall. Alle Backups werden stündlich automatisch in diesen Ordner hochgeladen.

**Was wiederhergestellt wird:**
- Hermes Desktop-Anwendung (Installation erforderlich)
- Hermes-Konfiguration, Sessions, Skills, Plugins, Memories
- TencentDB Memory-System (L0-L3 Gedächtnis)
- WebUI-Anwendung
- Backup-Automatisierung und Dashboard

---

## Schritt 1: Hermes Desktop installieren

1. Lade Hermes Desktop herunter von der offiziellen Website
2. Installiere die Anwendung auf dem neuen PC
3. Starte Hermes einmalig um das Basisverzeichnis (`~/.hermes/`) zu erstellen

---

## Schritt 2: Neuestes Backup wiederherstellen

**Empfohlen (auf dem eingerichteten PC):** Startmenü → „Hermes Backup Dashboard" →
bei der gewünschten Version **„↺ Wiederherstellen"** klicken. Der Restore läuft mit
Sicherheits-Snapshot der aktuellen `state.db` (Rollback möglich), Live-Protokoll im
Browser und anschließendem Gateway-Neustart. Der Web-Server lauscht ausschließlich
auf `127.0.0.1:8789` (kein Netzwerkzugriff, keine Anmeldung nötig).

**Manuell (auch nach PC-Ausfall über die CLI):**

```bash
# Gehe zum Nextcloud-Sync-Ordner (oder lade Backups manuell herunter)
cd "/home/luzcile/Nextcloud Luzcile/hermes/"

# Finde das neueste Backup
ls -t hermes-backup-*.zip | head -1

# Wiederherstellen (ersetzt bestehende Konfiguration)
hermes import hermes-backup-DD.MM.YYYY_HH:MM.zip --force
```

**Hinweis:** Das Backup enthält bereits die TencentDB-Daten in `~/.hermes/tencentdb/` — keine separate Wiederherstellung nötig.

---

## Schritt 3: TencentDB Gateway-Code installieren

Das Backup enthält die Daten, aber nicht den Gateway-Code. Dieser muss separat installiert werden:

```bash
# Klonen oder kopieren des MemoryCore-Repos
git clone https://github.com/your-repo/tencentdb-agent-memory.git ~/Werkbank/tencentdb-agent-memory/

# Oder vom alten PC kopieren (falls verfügbar)
cp -r /backup/Werkbank/tencentdb-agent-memory ~/Werkbank/

# Dependencies installieren
cd ~/Werkbank/tencentdb-agent-memory/repo/MemoryCore/
npm install
```

**Gateway-Konfiguration:** Die Datei `tdai-gateway.yaml` muss auf den korrekten Pfad zeigen:
```yaml
data:
  baseDir: "~/.hermes/tencentdb/memory-tdai"
```

---

## Schritt 4: Backup-Automatisierung wiederherstellen

```bash
# Kopiere Backup-Skripte vom alten PC oder erstelle neu
# (Skripte liegen im Nextcloud-Sync-Ordner unter /hermes/)

# Erstelle systemd user services
mkdir -p ~/.config/systemd/user/

# Hermes Backup Service und Timer
cat > ~/.config/systemd/user/hermes-backup.service << 'EOF'
[Unit]
Description=Hermes Hourly Backup
After=network-online.target

[Service]
Type=oneshot
ExecStart=/home/luzcile/hermes-auto-backup.sh
User=luzcile
EOF

cat > ~/.config/systemd/user/hermes-backup.timer << 'EOF'
[Unit]
Description=Hermes Hourly Backup Timer

[Timer]
OnCalendar=hourly
Persistent=true

[Install]
WantedBy=timers.target
EOF

# Dashboard Service und Timer
cat > ~/.config/systemd/user/hermes-backup-dashboard.service << 'EOF'
[Unit]
Description=Hermes Backup Dashboard Update

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 /home/luzcile/hermes-backup-dashboard.py
User=luzcile
EOF

cat > ~/.config/systemd/user/hermes-backup-dashboard.timer << 'EOF'
[Unit]
Description=Hermes Backup Dashboard Timer (every 5 minutes)

[Timer]
OnCalendar=*:0/5
Persistent=true

[Install]
WantedBy=timers.target
EOF

# Aktiviere Timer
systemctl --user daemon-reload
systemctl --user enable hermes-backup.timer
systemctl --user start hermes-backup.timer
systemctl --user enable hermes-backup-dashboard.timer
systemctl --user start hermes-backup-dashboard.timer
```

---

## Schritt 5: WebUI wiederherstellen

Seit 07.12.2026 (Skript v3) wird das WebUI auch als separates ZIP gesichert:
`hermes-webui-DD.MM.YYYY_HH:MM.zip` (ca. 11 MB, max. 14 Versionen) — Quellcode +
Konfiguration, **ohne** `.git`/`tests`/`docs`. Enthalten sind u. a. `server.py`,
`api/`, `static/`, `requirements.txt`, `.env` und die lokalen Watchdog-Skripte.

### Variante A: Restore aus dem WebUI-ZIP (Standard)

```bash
cd ~
unzip -o "/home/luzcile/Nextcloud Luzcile/hermes/hermes-webui-<NEUESTES>.zip" -d ~
# → ~/hermes-webui wird vollständig wiederhergestellt
cd ~/hermes-webui && ~/.hermes/hermes-agent/venv/bin/python3 -m pip install -r requirements.txt
```

Wichtig:
- `~/.hermes/webui/settings.json` (Login-Hash, Einstellungen) und Sessions liegen im
  **Haupt-Backup** und werden per `hermes import` (Schritt 2) wiederhergestellt.
- `.env` enthält lokale Pfade (HOST/PORT/STATE_DIR/HERMES_HOME …) — nach einer
  Neuinstallation prüfen, ob sie zum neuen System passen.
- Dependencies **nie** aus einem alten Backup zurückspielen — frisch via pip installieren.

### Variante B: Neuinstallation per git clone (Fallback, wenn das ZIP fehlt)

```bash
git clone https://github.com/nesquena/hermes-webui.git ~/hermes-webui
cd ~/hermes-webui && ~/.hermes/hermes-agent/venv/bin/python3 -m pip install -r requirements.txt
```

⚠️ Nachteil: Lokal vorhandene, nicht auf GitHub liegende Dateien fehlen dann —
insbesondere `.env` und `scripts/webui-watchdog.py`/`.sh`. Deshalb ist Variante A
der Standardweg; das WebUI-ZIP ist die erste Verteidigungslinie, der Clone die zweite.

### Dienst starten

```bash
systemctl --user restart hermes-webui
# Falls die Unit auf dem neuen System fehlt: ~/.config/systemd/user/hermes-webui.service
# neu anlegen (ExecStart = venv-python3 server.py, Environment=HERMES_WEBUI_HOST=0.0.0.0,
# WorkingDirectory=~/hermes-webui)
```

---

## Schritt 6: Verifikation

```bash
# Prüfe Backup-Status
cat ~/.hermes-backup-status.json | python3 -m json.tool

# Prüfe TencentDB Gateway
curl -s http://127.0.0.1:8420/health || echo "Gateway nicht erreichbar"

# Prüfe systemd Timer
systemctl --user status hermes-backup.timer
systemctl --user status hermes-backup-dashboard.timer

# Öffne Web-Dashboard mit Restore-Button
xdg-open "http://127.0.0.1:8789/"
# (statische Alternative, auch ohne laufenden Server:
#  "/home/luzcile/Nextcloud Luzcile/hermes/hermes-backup-dashboard.html")
```

---

## Wichtige Pfade und Konfigurationen

| Komponente | Pfad | Hinweis |
|---|---|---|
| Hermes-Home | `~/.hermes/` | Enthält alle Daten nach Wiederherstellung |
| TencentDB-Daten | `~/.hermes/tencentdb/memory-tdai/` | Im Backup enthalten |
| Gateway-Code | `~/Werkbank/tencentdb-agent-memory/repo/MemoryCore/` | Nicht im Backup — separat installieren |
| Gateway-Konfiguration | `.../MemoryCore/tdai-gateway.yaml` | Muss auf `~/.hermes/tencentdb/memory-tdai` zeigen |
| Backup-Skript | `~/hermes-auto-backup.sh` | Stündliche Backups |
| Dashboard-Skript | `~/hermes-backup-dashboard.py` | Alle 5 Minuten aktualisiert (statisches HTML) |
| Web-Dashboard-Skript | `~/hermes-backup-web.py` | Lokaler Server mit Restore-Button, Port 8789 (nur 127.0.0.1) |
| Dashboard-Launcher | `~/.local/bin/hermes-backup-dashboard` | Startet den Web-Server idempotent + öffnet den Browser |
| Startmenü-Eintrag | `~/.local/share/applications/hermes-backup-dashboard.desktop` | „Hermes Backup Dashboard" |
| Restore-Snapshots | `~/.hermes/pre-restore-snapshots/` | state.db-Sicherung vor jedem Restore |
| Backup-Ordner (Nextcloud) | `/home/luzcile/Nextcloud Luzcile/hermes/` | Ziel für automatische Backups |

---

## Troubleshooting

**Backup funktioniert nicht:**
```bash
# Prüfe Log
cat ~/.hermes-backup-cron.log

# Manuelles Backup testen
/home/luzcile/hermes-auto-backup.sh
```

**TencentDB Gateway startet nicht:**
```bash
# Prüfe Port 8420
ss -tlnp | grep 8420

# Logs prüfen
cat ~/.hermes/logs/memory_tencentdb/gateway.stderr.log
```

**Nextcloud-Sync funktioniert nicht:**
- Öffne Nextcloud Desktop Client manuell
- Prüfe ob Sync-Ordner korrekt konfiguriert ist

---

## Backup-Rotation

- Stündliche Vollbackups
- Maximal 14 Versionen werden aufbewahrt (ca. 2 Tage)
- Älteste Backups werden automatisch gelöscht
- Dateinamen: `hermes-backup-DD.MM.YYYY_HH:MM.zip` (Haupt-Backup) sowie seit 07.12.2026 `hermes-webui-DD.MM.YYYY_HH:MM.zip` (WebUI-Quellcode + Konfiguration, ca. 11 MB) — beide Typen werden separat gezählt und rotiert, jeweils max. 14 Versionen
