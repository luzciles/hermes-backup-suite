#!/usr/bin/env python3
"""Generate Hermes Backup Dashboard HTML.

Die Backups-Liste kommt aus einem DIREKTEN PLATTEN-SCAN (Gegenprüfung):
Das Dashboard kann nicht mehr Backups anzeigen, als tatsächlich im
Nextcloud-Ordner liegen. Die Status-JSON dient nur als Infoquelle für
Status/Meldungen; veraltete Einträge dort werden ausgeblendet und nur
als Hinweis markiert.
"""

import json
import os
import subprocess
from datetime import datetime

STATUS_FILE = os.path.expanduser("~/.hermes-backup-status.json")
SYNC_STATUS_FILE = os.path.expanduser("~/.werkbank-sync-status.json")
BACKUP_DIR = os.path.expanduser("~/Nextcloud Luzcile/hermes")
WERKBANK_DIR = os.path.expanduser("~/Nextcloud Luzcile/Werkbank")
AMETHYST_DIR = os.path.expanduser("~/Nextcloud Luzcile/amethyst")
OUTPUT_FILE = os.path.join(BACKUP_DIR, "hermes-backup-dashboard.html")
MAX_BACKUPS = 14


def load_sync_status():
    try:
        with open(SYNC_STATUS_FILE, 'r') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def disk_size(path):
    """Groesse eines Verzeichnisses (du -sh), sonst '—'."""
    try:
        r = subprocess.run(["du", "-sh", path], capture_output=True, text=True,
                           timeout=30)
        if r.returncode == 0:
            return r.stdout.split()[0]
    except Exception:
        pass
    return "—"


def load_status():
    try:
        with open(STATUS_FILE, 'r') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {
            "status": "idle",
            "last_backup": None,
            "last_success": None,
            "last_error": None,
            "backups": []
        }


def scan_backups():
    """Backups, die TATSÄCHLICH auf der Platte liegen (neueste zuerst)."""
    items = []
    try:
        names = os.listdir(BACKUP_DIR)
    except OSError:
        names = []
    for name in names:
        if not (name.startswith("hermes-backup-") and name.endswith(".zip")):
            continue
        path = os.path.join(BACKUP_DIR, name)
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
    return items[:MAX_BACKUPS]


def stale_entries(status, disk_files):
    """JSON-Einträge, deren Datei nicht mehr auf der Platte existiert."""
    return [b for b in status.get("backups", [])
            if b.get("file") not in disk_files]


def format_timestamp(ts):
    if not ts:
        return "—"
    try:
        dt = datetime.fromisoformat(str(ts).replace('Z', '+00:00'))
        return dt.strftime("%d.%m.%Y %H:%M")
    except (ValueError, AttributeError):
        return str(ts)


def generate_html(status, backups, n_stale, sync_status=None, werkbank_size="—", amethyst_size="—"):
    sync_status = sync_status or {}
    status_color = {
        "idle": "#6b7280",
        "running": "#3b82f6",
        "success": "#10b981",
        "error": "#ef4444"
    }.get(status["status"], "#6b7280")

    status_label = {
        "idle": "Inaktiv",
        "running": "Backup läuft...",
        "success": "Letztes Backup erfolgreich",
        "error": "Letztes Backup fehlgeschlagen"
    }.get(status["status"], "Unbekannt")

    backups_html = ""
    for backup in backups:
        filename = os.path.basename(backup.get("file", ""))
        backups_html += f"""
        <div class="backup-item">
            <span class="backup-name">{filename}</span>
            <span class="backup-meta">{format_timestamp(backup.get('timestamp'))} • {backup.get('size', '—')}</span>
        </div>"""

    if not backups_html:
        backups_html = '<div class="empty">Noch keine Backups vorhanden</div>'

    stale_html = ""
    if n_stale:
        stale_html = f"""
        <div class="stale-warning">⚠ Hinweis: {n_stale} Einträge in der Status-Datei
        existieren nicht mehr auf der Platte und werden nicht angezeigt.</div>"""

    return f"""<!DOCTYPE html>
<html lang="de">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Hermes Backup Dashboard</title>
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: #111827;
            color: #f9fafb;
            padding: 2rem;
            min-height: 100vh;
        }}
        .container {{ max-width: 800px; margin: 0 auto; }}
        h1 {{
            font-size: 1.5rem;
            margin-bottom: 1.5rem;
            display: flex;
            align-items: center;
            gap: 0.5rem;
        }}
        .status-card {{
            background: #1f2937;
            border-radius: 0.75rem;
            padding: 1.5rem;
            margin-bottom: 1.5rem;
            border-left: 4px solid {status_color};
        }}
        .status-label {{
            font-size: 1.25rem;
            font-weight: 600;
            color: {status_color};
            margin-bottom: 0.5rem;
        }}
        .status-detail {{
            font-size: 0.875rem;
            color: #9ca3af;
        }}
        .backups-card {{
            background: #1f2937;
            border-radius: 0.75rem;
            padding: 1.5rem;
        }}
        .backups-title {{
            font-size: 1rem;
            font-weight: 600;
            margin-bottom: 1rem;
            color: #d1d5db;
        }}
        .backup-item {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding: 0.75rem 0;
            border-bottom: 1px solid #374151;
        }}
        .backup-item:last-child {{ border-bottom: none; }}
        .backup-name {{ font-size: 0.875rem; color: #f9fafb; }}
        .backup-meta {{ font-size: 0.75rem; color: #6b7280; }}
        .empty {{
            text-align: center;
            padding: 2rem;
            color: #6b7280;
            font-style: italic;
        }}
        .stale-warning {{
            margin-top: 1rem;
            padding: 0.75rem;
            border-radius: 0.5rem;
            background: #78350f;
            color: #fef3c7;
            font-size: 0.8rem;
        }}
        .updated {{
            text-align: right;
            margin-top: 1rem;
            font-size: 0.75rem;
            color: #4b5563;
        }}
    </style>
</head>
<body>
    <div class="container">
        <h1>🛡️ Hermes Backup Dashboard</h1>
        
        <div class="status-card">
            <div class="status-label">{status_label}</div>
            <div class="status-detail">
                Letzter Erfolg: {format_timestamp(status.get('last_success'))}<br>
                {'Letzter Fehler: ' + (status.get('last_error') or '—') if status.get('last_error') else ''}
            </div>
        </div>

        <div class="backups-card">
            <div class="backups-title">Letzte Backups ({len(backups)} auf der Platte)</div>
            {backups_html}{stale_html}
        </div>

        <div class="backups-card" style="margin-top: 1.5rem;">
            <div class="backups-title">Nextcloud-Sync (Werkbank + Amethyst, täglich 02:00)</div>
            <div class="status-detail">
                Status: {sync_status.get('status', '—')} ·
                Letzter Sync: {format_timestamp(sync_status.get('last_run'))} ·
                Letzter Erfolg: {format_timestamp(sync_status.get('last_success'))}
                {(' · Letzter Fehler: ' + (sync_status.get('last_error') or '—')) if sync_status.get('last_error') else ''}<br>
                Werkbank-Kopie: {werkbank_size} ({'vorhanden' if os.path.isdir(WERKBANK_DIR) else 'fehlt'}) ·
                Amethyst-Kopie: {amethyst_size} ({'vorhanden' if os.path.isdir(AMETHYST_DIR) else 'fehlt'})
            </div>
        </div>

        <div class="updated">Aktualisiert: {datetime.now().strftime('%d.%m.%Y %H:%M:%S')}</div>
    </div>
</body>
</html>"""


status = load_status()
backups = scan_backups()
disk_files = {b["file"] for b in backups}
n_stale = len(stale_entries(status, disk_files))
sync_status = load_sync_status()
html = generate_html(status, backups, n_stale, sync_status,
                     disk_size(WERKBANK_DIR) if os.path.isdir(WERKBANK_DIR) else "—",
                     disk_size(AMETHYST_DIR) if os.path.isdir(AMETHYST_DIR) else "—")

os.makedirs(os.path.dirname(OUTPUT_FILE), exist_ok=True)
with open(OUTPUT_FILE, 'w') as f:
    f.write(html)

print(f"Dashboard updated: {OUTPUT_FILE} "
      f"({len(backups)} Backups auf Platte, {n_stale} veraltete JSON-Einträge ausgeblendet)")