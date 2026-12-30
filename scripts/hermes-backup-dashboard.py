#!/usr/bin/env python3
"""Backup Suite Dashboard (statisch, alle 5 Minuten neu generiert).

Zentrale Ansicht aller Sicherungen und Syncs:
  - Hermes-Backup / WebUI-Backup / System-Backup (ZIPs in Nextcloud/hermes)
  - Nextcloud-Sync (Amethyst, Prism, Mailcraft, Steam, Obsidian-Vault,
    Flatpak-Daten, Dokumente, Config) — mit Live-Fortschritt aus dem
    rsync-Progress des Sync-Logs
  - Zweitkopie der ZIPs auf der zweiten Platte

Die Backups-Liste kommt aus einem DIREKTEN PLATTEN-SCAN (Gegenprüfung):
Das Dashboard kann nicht mehr Backups anzeigen, als tatsächlich im
Nextcloud-Ordner liegen. Status-JSONs dienen nur als Infoquelle für
Status/Meldungen, Dauern und Phasen.
"""

import json
import os
import re
import subprocess
from datetime import datetime

STATUS_FILE = os.path.expanduser("~/.hermes-backup-status.json")
SYNC_STATUS_FILE = os.path.expanduser("~/.werkbank-sync-status.json")
MIRROR_STATUS_FILE = os.path.expanduser("~/.hermes-zip-mirror-status.json")
KICODING_STATUS_FILE = os.path.expanduser("~/.kicoding-sync-status.json")
SYNC_LOG = os.path.expanduser("~/.werkbank-sync.log")
NC = os.path.expanduser("~/Nextcloud Luzcile")
NC_BACKUP = os.path.join(NC, "Backup suite")
BACKUP_DIR = os.path.join(NC_BACKUP, "hermes")
MIRROR_DIR = "/mnt/e4f4576e-7971-4839-967b-2fb43796dfb5/hermes-backup"
OUTPUT_FILE = os.path.join(BACKUP_DIR, "hermes-backup-dashboard.html")
MAX_BACKUPS = 14

# Nextcloud-Sync-Ziele: (Anzeigename, Zielverzeichnis)
SYNC_TARGETS = [
    ("Werkbank (live, Nextcloud-Client)", os.path.join(NC_BACKUP, "Werkbank")),
    ("Amethyst (Profile + Games)", os.path.join(NC_BACKUP, "amethyst")),
    ("Prism Launcher", os.path.join(NC_BACKUP, "prism-launcher")),
    ("Mailcraft", os.path.join(NC_BACKUP, "mailcraft")),
    ("Steam-Userdata", os.path.join(NC_BACKUP, "steam")),
    ("Obsidian-Vault", os.path.join(NC_BACKUP, "obsidian-vault")),
    ("Flatpak-Daten", os.path.join(NC_BACKUP, "flatpak-data")),
    ("Dokumente", os.path.join(NC_BACKUP, "dokumente")),
    ("App-Configs", os.path.join(NC_BACKUP, "config")),
    ("Kicoding (Sicherheitskopie)", os.path.join(NC_BACKUP, "kicoding")),
]

RSYNC_PROGRESS_RE = re.compile(
    r"^\s*\d+\s+(\d+)%\s+([\d.]+[KMGT]?B/s)\s+(\d+:\d+:\d+)\s+\(xfer#\d+,\s*to-chk=(\d+)/(\d+)\)"
)


def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {} if default is None else default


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


def scan_zips(prefix):
    """(Anzahl, neueste mtime, neueste Groesse) der ZIPs mit Prefix auf Platte."""
    items = []
    try:
        for name in os.listdir(BACKUP_DIR):
            if name.startswith(prefix) and name.endswith(".zip"):
                try:
                    items.append((os.stat(os.path.join(BACKUP_DIR, name)).st_mtime,
                                  os.stat(os.path.join(BACKUP_DIR, name)).st_size))
                except OSError:
                    pass
    except OSError:
        pass
    items.sort(reverse=True)
    if not items:
        return 0, None, "—"
    return len(items), datetime.fromtimestamp(items[0][0]), \
        f"{items[0][1] / 1024 / 1024:.0f}M"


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


def fmt_ts(ts):
    if not ts:
        return "—"
    try:
        dt = datetime.fromisoformat(str(ts).replace('Z', '+00:00'))
        return dt.strftime("%d.%m.%Y %H:%M")
    except (ValueError, AttributeError):
        return str(ts)


def fmt_duration(sec):
    if sec is None:
        return "—"
    try:
        sec = int(sec)
    except (TypeError, ValueError):
        return "—"
    if sec < 60:
        return f"{sec} s"
    return f"{sec // 60}:{sec % 60:02d} min"


def elapsed_from(iso):
    """Sekunden seit ISO-Zeitstempel, sonst None."""
    try:
        return max(0, int((datetime.now() - datetime.fromisoformat(
            str(iso).replace('Z', '+00:00'))).total_seconds()))
    except (ValueError, AttributeError, TypeError):
        return None


def parse_rsync_progress():
    """Letzte rsync-Progress-Zeile aus dem Sync-Log (Live-Fortschritt)."""
    try:
        with open(SYNC_LOG, "rb") as fh:
            fh.seek(max(0, os.path.getsize(SYNC_LOG) - 8192))
            tail = fh.read().decode("utf-8", errors="replace")
    except Exception:
        return None
    for line in reversed(tail.splitlines()):
        m = RSYNC_PROGRESS_RE.match(line)
        if m:
            pct, speed, eta, done, total = m.groups()
            return (f"{pct}% · {speed} · ETA {eta} · "
                    f"{total - int(done)}/{total} Dateien offen")
    return None


def running_text(status_data):
    """'läuft seit X · Phase' + ETA-Schätzung aus der letzten Dauer."""
    if status_data.get("status") != "running":
        return "—"
    elapsed = elapsed_from(status_data.get("started_at"))
    text = f"läuft seit {fmt_duration(elapsed)}"
    if status_data.get("phase"):
        text += f" · {status_data['phase']}"
    last_dur = status_data.get("duration_seconds")
    if elapsed is not None and last_dur:
        rest = max(0, int(last_dur) - elapsed)
        text += f" · geschätzt fertig in ~{fmt_duration(rest)}"
    return text


def status_color(state):
    return {"running": "#3b82f6", "success": "#10b981", "error": "#ef4444"}.get(
        state, "#6b7280")


def generate_html(status, backups, n_stale, sync_status, mirror_status, kicoding_status):
    status_color_main = status_color(status.get("status", "idle"))
    if status.get("status") == "running":
        label_main = f"Backup läuft… ({running_text(status)})"
    elif status.get("skipped"):
        label_main = "Keine Änderungen seit letztem Backup (gegengeprüft)"
    elif status.get("status") == "success":
        label_main = "Letztes Backup erfolgreich"
    elif status.get("status") == "error":
        label_main = "Letztes Backup fehlgeschlagen"
    else:
        label_main = "Inaktiv"

    backups_html = ""
    for backup in backups:
        filename = os.path.basename(backup.get("file", ""))
        backups_html += f"""
        <div class="backup-item">
            <span class="backup-name">{filename}</span>
            <span class="backup-meta">{fmt_ts(backup.get('timestamp'))} • {backup.get('size', '—')}</span>
        </div>"""
    if not backups_html:
        backups_html = '<div class="empty">Noch keine Backups vorhanden</div>'

    stale_html = ""
    if n_stale:
        stale_html = f"""
        <div class="stale-warning">⚠ Hinweis: {n_stale} Einträge in der Status-Datei
        existieren nicht mehr auf der Platte und werden nicht angezeigt.</div>"""

    # --- Backup Suite: Job-Tabelle ---
    n_webui, t_webui, _ = scan_zips("hermes-webui-")
    n_system, t_system, _ = scan_zips("hermes-system-")
    n_main = len(backups)

    progress = parse_rsync_progress() if sync_status.get("status") == "running" else None
    sync_running = running_text(sync_status)
    if progress:
        sync_running = f"{sync_running} · {progress}"

    jobs = [
        ("Hermes-Backup (Haupt)", "~/.hermes",
         f"Nextcloud/hermes (hermes-backup-*.zip, {n_main} auf Platte)",
         status.get("status", "idle"), status.get("last_success"),
         status.get("duration_seconds"), running_text(status)),
        ("WebUI-Backup", "~/hermes-webui",
         f"Nextcloud/hermes (hermes-webui-*.zip, {n_webui} auf Platte)",
         "success" if n_webui else "idle", t_webui, None, "—"),
        ("System-Backup", "Units, Skripte, Patches, SSH, Browser",
         f"Nextcloud/hermes (hermes-system-*.zip, {n_system} auf Platte)",
         "success" if n_system else "idle", t_system, None, "—"),
        ("Nextcloud-Sync (9 Blöcke)", "Amethyst, Prism, Mailcraft, Steam, Vault, Flatpak, Dokumente, Config",
         "Nextcloud (siehe Ziele unten)",
         sync_status.get("status", "idle"), sync_status.get("last_success"),
         sync_status.get("duration_seconds"), sync_running),
        ("Zweitkopie (2. Platte)", "Nextcloud/hermes",
         "2. Platte /hermes-backup",
         mirror_status.get("status", "idle"), mirror_status.get("last_success"),
         mirror_status.get("duration_seconds"), running_text(mirror_status)),
        ("Kicoding-Sync", "ICM-Projekte (zweite Kopie)",
         "Nextcloud/kicoding",
         kicoding_status.get("status", "idle"), kicoding_status.get("last_success"),
         kicoding_status.get("duration_seconds"), running_text(kicoding_status)),
    ]

    rows = ""
    for name, src, dst, state, last_ok, dur, prog in jobs:
        rows += f"""
        <tr>
            <td><strong>{name}</strong><br><span class="muted">{src} → {dst}</span></td>
            <td style="color:{status_color(state)}">{state}</td>
            <td>{fmt_ts(last_ok)}</td>
            <td>{fmt_duration(dur)}</td>
            <td>{prog}</td>
        </tr>"""

    targets_html = ""
    for name, path in SYNC_TARGETS:
        targets_html += f"""
        <div class="backup-item">
            <span class="backup-name">{name}</span>
            <span class="backup-meta">{disk_size(path) if os.path.isdir(path) else 'fehlt'} · {'vorhanden' if os.path.isdir(path) else 'fehlt'}</span>
        </div>"""

    return f"""<!DOCTYPE html>
<html lang="de">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Hermes Backup Suite</title>
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: #111827; color: #f9fafb; padding: 2rem; min-height: 100vh;
        }}
        .container {{ max-width: 1000px; margin: 0 auto; }}
        h1 {{ font-size: 1.5rem; margin-bottom: 1.5rem; display: flex; align-items: center; gap: 0.5rem; }}
        .card {{ background: #1f2937; border-radius: 0.75rem; padding: 1.5rem; margin-bottom: 1.5rem; }}
        .status-card {{ border-left: 4px solid {status_color_main}; }}
        .status-label {{ font-size: 1.25rem; font-weight: 600; color: {status_color_main}; margin-bottom: 0.5rem; }}
        .status-detail {{ font-size: 0.875rem; color: #9ca3af; }}
        .title {{ font-size: 1rem; font-weight: 600; margin-bottom: 1rem; color: #d1d5db; }}
        .backup-item {{ display: flex; justify-content: space-between; align-items: center; padding: 0.75rem 0; border-bottom: 1px solid #374151; }}
        .backup-item:last-child {{ border-bottom: none; }}
        .backup-name {{ font-size: 0.875rem; }}
        .backup-meta {{ font-size: 0.75rem; color: #6b7280; }}
        .muted {{ color: #6b7280; font-size: 0.75rem; }}
        table {{ width: 100%; border-collapse: collapse; font-size: 0.875rem; }}
        th, td {{ text-align: left; padding: 0.6rem 0.5rem; border-bottom: 1px solid #374151; vertical-align: top; }}
        th {{ color: #9ca3af; font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.04em; }}
        .empty {{ text-align: center; padding: 2rem; color: #6b7280; font-style: italic; }}
        .stale-warning {{ margin-top: 1rem; padding: 0.75rem; border-radius: 0.5rem; background: #78350f; color: #fef3c7; font-size: 0.8rem; }}
        .updated {{ text-align: right; margin-top: 1rem; font-size: 0.75rem; color: #4b5563; }}
    </style>
</head>
<body>
    <div class="container">
        <h1>🛡️ Hermes Backup Suite</h1>

        <div class="card status-card">
            <div class="status-label">{label_main}</div>
            <div class="status-detail">
                Letzter Erfolg: {fmt_ts(status.get('last_success'))}<br>
                {'Letzter Fehler: ' + (status.get('last_error') or '—') if status.get('last_error') else ''}
            </div>
        </div>

        <div class="card">
            <div class="title">Alle Sicherungen &amp; Syncs (stündlich, mit Änderungsprüfung)</div>
            <table>
                <tr><th>Job</th><th>Status</th><th>Letzter Erfolg</th><th>Dauer</th><th>Fortschritt / ETA</th></tr>
                {rows}
            </table>
        </div>

        <div class="card">
            <div class="title">Nextcloud-Sync-Ziele</div>
            {targets_html}
        </div>

        <div class="card">
            <div class="title">Letzte Backups ({len(backups)} auf der Platte)</div>
            {backups_html}{stale_html}
        </div>

        <div class="updated">Aktualisiert: {datetime.now().strftime('%d.%m.%Y %H:%M:%S')}</div>
    </div>
</body>
</html>"""


status = load_json(STATUS_FILE, {"status": "idle", "last_backup": None,
                                 "last_success": None, "last_error": None,
                                 "backups": []})
backups = scan_backups()
disk_files = {b["file"] for b in backups}
n_stale = len([b for b in status.get("backups", [])
               if b.get("file") not in disk_files])
sync_status = load_json(SYNC_STATUS_FILE)
mirror_status = load_json(MIRROR_STATUS_FILE)
kicoding_status = load_json(KICODING_STATUS_FILE)
html = generate_html(status, backups, n_stale, sync_status, mirror_status, kicoding_status)

os.makedirs(os.path.dirname(OUTPUT_FILE), exist_ok=True)
with open(OUTPUT_FILE, 'w') as f:
    f.write(html)

print(f"Dashboard updated: {OUTPUT_FILE} "
      f"({len(backups)} Backups auf Platte, {n_stale} veraltete JSON-Einträge ausgeblendet)")