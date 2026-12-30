#!/usr/bin/env python3
"""
Backup Suite — eigenständiges Backup-Programm für diesen PC.

Zentrale Ansicht aller Sicherungen (aufklappbar je Backup-Art), Detailansicht
mit Inhalt/Umfang, Prüfung aller Quellen und Wiederherstellung — komplett
ohne Hermes. `hermes import` wird nur als letzter Schritt genutzt, falls die
Hermes-Binary vorhanden ist.

Granularität (wie Veeam): Wiederherstellung auf drei Ebenen —
  1. ganzes Backup (ZIP / Sync-Ziel / Programm),
  2. einzelne Dateien/Ordner aus ZIPs (inkl. „nur Sessions"),
  3. einzelne Unterordner aus Nextcloud-Sync-Zielen (z. B. nur ein Spiel).

Endpoints:
  GET  /            Dashboard (Live-Scan aller Sicherungsquellen)
  GET  /api/ping    Health-Check
  GET  /api/job     Status des laufenden Jobs (Prüfung/Restore)
  GET  /api/detail  Detailansicht: kind=zip&file=...[&prefix=...] oder kind=sync&target=...
  POST /api/check   Alle Quellen prüfen (Job mit Live-Log)
  POST /api/restore-all  Alles wiederherstellen (Job; {"dry_run": true} möglich)
  POST /api/restore      Einzelnes hermes-backup-*.zip wiederherstellen
  POST /api/restore-zip  Einzelnes hermes-webui-/hermes-system-*.zip
  POST /api/restore-zip-files  Ausgewählte Dateien/Ordner aus einem ZIP
  POST /api/restore-sync  Einzelnes Nextcloud-Sync-Ziel zurückspielen
  POST /api/restore-sync-subdirs  Ausgewählte Unterordner eines Sync-Ziels
  POST /api/restore-program  Einzelnes Programm wiederherstellen

Sicherheit: Bindung nur an 127.0.0.1 — keine Netzwerk-Zugriffe von außen,
deshalb keine Authentifizierung. Dateinamen werden strikt gegen die
ZIP-Muster validiert, Pfade gegen die echte ZIP-Inhaltsliste bzw. die
Quellordner geprüft (kein `..`, keine absoluten Pfade).
"""
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HOME = os.path.expanduser("~")
BACKUP_DIR = os.path.join(HOME, "Nextcloud Luzcile", "hermes")
NC = os.path.join(HOME, "Nextcloud Luzcile")
MIRROR_DIR = "/mnt/e4f4576e-7971-4839-967b-2fb43796dfb5/hermes-backup"
STATUS_FILE = os.path.join(HOME, ".hermes-backup-status.json")
SYNC_STATUS_FILE = os.path.join(HOME, ".werkbank-sync-status.json")
MIRROR_STATUS_FILE = os.path.join(HOME, ".hermes-zip-mirror-status.json")
STATE_DB = os.path.join(HOME, ".hermes", "state.db")
SNAPSHOT_DIR = os.path.join(HOME, ".hermes", "pre-restore-snapshots")
MEMORYCORE_DIR = os.path.join(HOME, "Werkbank", "tencentdb-agent-memory", "repo", "MemoryCore")
CORESPREAD_DIR = os.path.join(HOME, "Werkbank", "kicoding", "projekte Hermes AGent",
                              "Programm um CPU Last von Spielen auf alle kerne zu verteilen")
MAX_BACKUPS = 14
PORT = 8789

ZIP_RES = {
    "hermes": re.compile(r"^hermes-backup-\d{2}\.\d{2}\.\d{4}_\d{2}:\d{2}\.zip$"),
    "webui": re.compile(r"^hermes-webui-\d{2}\.\d{2}\.\d{4}_\d{2}:\d{2}\.zip$"),
    "system": re.compile(r"^hermes-system-\d{2}\.\d{2}\.\d{4}_\d{2}:\d{2}\.zip$"),
}

# Nextcloud-Sync-Ziele: key, Anzeigename, Quelle (Nextcloud), Ziel (Home), rsync-Flags
SYNC_TARGETS = [
    {"key": "amethyst-config", "name": "Amethyst-Config",
     "desc": "Mod-Profile, Listen & Einstellungen des Mod-Managers",
     "src": os.path.join(NC, "amethyst", "config"),
     "dst": os.path.join(HOME, ".config", "AmethystModManager"), "flags": ["--delete"]},
    {"key": "amethyst-share", "name": "Amethyst-Share",
     "desc": "Daten & Zwischenspeicher des Mod-Managers",
     "src": os.path.join(NC, "amethyst", "share"),
     "dst": os.path.join(HOME, ".local", "share", "AmethystModManager"), "flags": ["--delete"]},
    {"key": "amethyst-flatpak", "name": "Amethyst-Flatpak-Daten",
     "desc": "Gesamte Daten des Amethyst-Flatpaks (ohne Cache)",
     "src": os.path.join(NC, "amethyst", "flatpak-data"),
     "dst": os.path.join(HOME, ".var", "app", "io.github.Amethyst.ModManager", "data"),
     "flags": ["--delete", "--exclude", "cache/"]},
    {"key": "games", "name": "Amethyst Games (Profile + aktive Mods)",
     "desc": "Installierte Spiele & aktive Mods (Fallout 4, Starfield, …)",
     "src": os.path.join(NC, "amethyst", "games"),
     "dst": os.path.join(HOME, "Games", "Amethyst"), "flags": ["--delete"]},
    {"key": "prism", "name": "Prism Launcher (Minecraft-Instanzen)",
     "desc": "Minecraft-Instanzen, Mods & Welten",
     "src": os.path.join(NC, "prism-launcher", "data"),
     "dst": os.path.join(HOME, ".var", "app", "org.prismlauncher.PrismLauncher", "data"),
     "flags": ["--delete"]},
    {"key": "mailcraft-files", "name": "Mailcraft (Konto-Dateien)",
     "desc": "E-Mail-Konten & Nachrichten-Archive",
     "src": os.path.join(NC, "mailcraft", "files"),
     "dst": os.path.join(HOME, "Dokumente", "MailCraft Files"), "flags": ["--delete"]},
    {"key": "mailcraft-share", "name": "Mailcraft (Share)",
     "desc": "Daten & Einstellungen des E-Mail-Clients",
     "src": os.path.join(NC, "mailcraft", "share"),
     "dst": os.path.join(HOME, ".local", "share", "mailcraft"), "flags": ["--delete"]},
    {"key": "steam", "name": "Steam-Userdata",
     "desc": "Spiel-Einstellungen, Controller-Configs & Screenshots",
     "src": os.path.join(NC, "steam", "userdata"),
     "dst": os.path.join(HOME, ".local", "share", "Steam", "userdata"), "flags": []},
    {"key": "obsidian-vault", "name": "Obsidian-Vault",
     "desc": "Notizen, Plugins & Workspace-Einstellungen",
     "src": os.path.join(NC, "obsidian-vault"),
     "dst": os.path.join(HOME, "Dokumente", "obsidian", "Torbens-Vault"), "flags": ["--delete"]},
    {"key": "dokumente", "name": "Dokumente",
     "desc": "Eigene Dokumente (ohne MailCraft Files)",
     "src": os.path.join(NC, "dokumente"),
     "dst": os.path.join(HOME, "Dokumente"),
     "flags": ["--delete", "--exclude", "MailCraft Files/"]},
    {"key": "config", "name": "App-Configs (~/.config)",
     "desc": "Einstellungen aller Anwendungen (ohne Cache)",
     "src": os.path.join(NC, "config"),
     "dst": os.path.join(HOME, ".config"), "flags": []},
    {"key": "appimages", "name": "AppImages",
     "desc": "Tragbare Programme (Unsloth, LiquidFrames, …)",
     "src": os.path.join(NC, "appimages"),
     "dst": os.path.join(HOME, "AppImages"), "flags": ["--delete"]},
    {"key": "flatpak-data", "name": "Flatpak-Daten (alle Apps)",
     "desc": "Nutzerdaten aller Flatpaks (ohne Cache)",
     "src": os.path.join(NC, "flatpak-data"),
     "dst": os.path.join(HOME, ".var", "app"), "flags": ["SPECIAL"]},
]
TARGET_BY_KEY = {t["key"]: t for t in SYNC_TARGETS}

SYNC_CATEGORIES = [
    {"key": "amethyst", "icon": "🎮", "title": "Amethyst", "desc": "Mod-Manager, Profile & aktive Mods",
     "members": ["amethyst-config", "amethyst-share", "amethyst-flatpak", "games"]},
    {"key": "programme", "icon": "💻", "title": "Programme & Daten", "desc": "Prism Launcher, AppImages & Flatpaks",
     "members": ["prism", "appimages", "flatpak-data"]},
    {"key": "email", "icon": "✉️", "title": "E-Mail", "desc": "Mailcraft-Konten & Nachrichten",
     "members": ["mailcraft-files", "mailcraft-share"]},
    {"key": "steam", "icon": "🎮", "title": "Steam", "desc": "Steam-Einstellungen & Screenshots",
     "members": ["steam"]},
    {"key": "obsidian", "icon": "📝", "title": "Obsidian", "desc": "Notizen & Einstellungen",
     "members": ["obsidian-vault"]},
    {"key": "dokumente", "icon": "📁", "title": "Dokumente & Einstellungen", "desc": "Dokumente & App-Configs",
     "members": ["dokumente", "config"]},
]

# Einzelprogramme: key, Anzeigename, Status-Prüfung (schnell), Restore-Funktion
def _cmd_ok(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, timeout=15).returncode == 0
    except Exception:
        return False


def _prog_ktquant_status():
    img = _cmd_ok(["docker", "image", "inspect", "stilldeadcode/radiance:2.13.0"])
    start = os.path.isfile(os.path.join(HOME, ".local", "bin", "ktquant-m470-start"))
    return f"Image 2.13.0: {'vorhanden' if img else 'FEHLT'} · Start-Skript: {'da' if start else 'FEHLT'}"


def _prog_corespread_status():
    return "installiert" if os.path.isfile(os.path.join(HOME, ".local", "bin", "corespread")) else "FEHLT"


def _prog_chatterbox_status():
    ok = os.path.isfile(os.path.join(HOME, "Werkbank", "chatterbox-tts", ".venv", "bin", "python")) \
        and os.path.isdir(os.path.join(HOME, "Werkbank", "chatterbox-tts", "server-repo"))
    return "installiert" if ok else "FEHLT"


def _prog_esphome_status():
    return "installiert" if os.path.isfile(os.path.join(HOME, ".local", "share", "esphome-venv", "bin", "esphome")) else "FEHLT"


def _prog_camofox_status():
    return "installiert" if os.path.isfile(os.path.join(HOME, ".local", "bin", "camofox_search")) else "FEHLT"


def _prog_appimages_status():
    try:
        n = len([f for f in os.listdir(os.path.join(HOME, "AppImages")) if f.endswith(".appimage")])
        return f"{n} AppImages"
    except OSError:
        return "FEHLT"


def _prog_hermes_status():
    return "installiert" if shutil.which("hermes") else "FEHLT"


def _prog_amethyst_status():
    return "installiert" if _flatpak_installed("io.github.Amethyst.ModManager") else "FEHLT"


def _prog_prism_status():
    return "installiert" if _flatpak_installed("org.prismlauncher.PrismLauncher") else "FEHLT"


def _prog_obsidian_status():
    return "installiert" if _flatpak_installed("md.obsidian.Obsidian") else "FEHLT"


# Zentrales Programm-Register (13a): eine Quelle für alle Programme.
# install_type steuert die Gruppierung unter PC -> Programme; root -> Passwort-Dialog.
# data: Beschreibung der Nutzerdaten, die per "Daten wiederherstellen" zurückkommen.
PROGRAMS = [
    {"key": "amethyst", "name": "Amethyst (Mod-Manager)", "icon": "🎮",
     "install_type": "flatpak", "root": False,
     "desc": "Mod-Manager für Spiele — Profile, aktive Mods, Spielordner",
     "data": "Config, Share, Flatpak-Daten, Games (Profile + aktive Mods)",
     "status": _prog_amethyst_status},
    {"key": "prism", "name": "Prism Launcher", "icon": "⛏️",
     "install_type": "flatpak", "root": False,
     "desc": "Minecraft-Launcher mit eigenen Instanzen",
     "data": "Minecraft-Instanzen (Prism-Daten)",
     "status": _prog_prism_status},
    {"key": "obsidian", "name": "Obsidian", "icon": "📝",
     "install_type": "flatpak", "root": False,
     "desc": "Notizen-App mit Vaults (z. B. Torbens-Vault)",
     "data": "Vaults + App-Einstellungen",
     "status": _prog_obsidian_status},
    {"key": "hermes", "name": "Hermes", "icon": "🧠",
     "install_type": "andere", "root": False, "update": True,
     "desc": "KI-Assistent (CLI + Desktop-App) — Programm frisch installieren, Daten separat",
     "data": "Config, Skills, Sessions, Erinnerungen (TencentDB), Plugins, Cronjobs",
     "status": _prog_hermes_status},
    {"key": "ktquant", "name": "ktquant (Radiance)", "icon": "⚡",
     "install_type": "andere", "root": False,
     "desc": "Lokales LLM über Radiance/Docker — Startmenü-Buttons ktquant-m470-start/-stop",
     "data": "Start-/Stop-Skripte (aus System-ZIP)",
     "status": _prog_ktquant_status},
    {"key": "corespread", "name": "corespread", "icon": "🧵",
     "install_type": "andere", "root": False,
     "desc": "Verteilt die CPU-Last von Spielen auf alle Kerne",
     "data": "Projektordner (live über Nextcloud)",
     "status": _prog_corespread_status},
    {"key": "chatterbox", "name": "Chatterbox-TTS", "icon": "🔊",
     "install_type": "andere", "root": False,
     "desc": "Lokale Text-zu-Sprache (TTS) als eigener Dienst",
     "data": "Projektordner (live über Nextcloud)",
     "status": _prog_chatterbox_status},
    {"key": "esphome", "name": "ESPHome", "icon": "📡",
     "install_type": "andere", "root": False,
     "desc": "Firmware-Tool für ESP32/ESP8266-Sensoren (z. B. Begonie-Licht)",
     "data": "Konfigurationen (live über Nextcloud)",
     "status": _prog_esphome_status},
    {"key": "camofox", "name": "Camofox", "icon": "🥷",
     "install_type": "andere", "root": False,
     "desc": "Anti-Detect-Browser für Web-Recherchen",
     "data": "Such-Skript camofox_search (aus System-ZIP)",
     "status": _prog_camofox_status},
    {"key": "appimages", "name": "AppImages", "icon": "📦",
     "install_type": "appimage", "root": False,
     "desc": "Tragbare Programme: Unsloth, LiquidFrames, Goverlay, … (Datei = Programm)",
     "data": "Die AppImage-Dateien selbst (Sync-Kopie)",
     "status": _prog_appimages_status},
]
PROGRAM_BY_KEY = {p["key"]: p for p in PROGRAMS}
PROGRAM_GROUPS = [
    ("flatpak", "📦 Flatpak", "Per Flatpak aus dem Internet installieren"),
    ("snap", "📦 Snap", "Per Snap aus dem Internet installieren"),
    ("dnf", "📦 RPM / DNF", "System-Pakete — Installation braucht Root (Passwort)"),
    ("appimage", "📦 AppImage", "Tragbare Dateien — Kopie aus dem Nextcloud-Sync"),
    ("andere", "🧩 Andere (pip / venv / Git / Docker)", "Eigene Installationswege, frisch aus dem Internet"),
]
PC_NAME = os.uname().nodename if hasattr(os, "uname") else "PC"

_job = {"running": False, "kind": None, "target": None, "lines": [], "done": None, "ok": None}
_job_lock = threading.Lock()


# ---------- Helfer ----------

def human_size(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{int(n)} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def load_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def fmt_ts(ts):
    if not ts:
        return "—"
    try:
        return datetime.fromisoformat(str(ts).replace('Z', '+00:00')).strftime("%d.%m.%Y %H:%M")
    except (ValueError, AttributeError, TypeError):
        return str(ts)


def fmt_duration(sec):
    try:
        sec = int(sec)
    except (TypeError, ValueError):
        return "—"
    return f"{sec} s" if sec < 60 else f"{sec // 60}:{sec % 60:02d} min"


def notify(title, message):
    try:
        subprocess.run(["notify-send", "-t", "5000", title, message],
                       capture_output=True, timeout=10)
    except Exception:
        pass


def disk_size(path):
    try:
        r = subprocess.run(["du", "-sh", path], capture_output=True, text=True, timeout=60)
        if r.returncode == 0:
            return r.stdout.split()[0]
    except Exception:
        pass
    return "—"


def file_count(path):
    try:
        r = subprocess.run(["find", path, "-type", "f"], capture_output=True,
                           text=True, timeout=60)
        if r.returncode == 0:
            return len(r.stdout.splitlines())
    except Exception:
        pass
    return None


def newest_mtime(path):
    try:
        r = subprocess.run(["find", path, "-type", "f", "-printf", "%T@\\n"],
                           capture_output=True, text=True, timeout=60)
        if r.returncode == 0 and r.stdout.strip():
            return datetime.fromtimestamp(max(float(x) for x in r.stdout.splitlines()))
    except Exception:
        pass
    return None


def zip_ok(path):
    r = subprocess.run(["unzip", "-l", path], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
    return r.returncode == 0


def zip_listing(path):
    """(ok, entries[(name, size)], total_size) aus `unzip -l`."""
    try:
        r = subprocess.run(["unzip", "-l", path], capture_output=True, text=True,
                           timeout=120)
    except Exception:
        return False, [], 0
    if r.returncode != 0:
        return False, [], 0
    entries, total = [], 0
    for line in r.stdout.splitlines():
        # unzip -l-Format: "  Length   MM-DD-YYYY  HH:MM   Name"
        m = re.match(r"^\s*(\d+)\s+\d{2}-\d{2}-\d{4}\s+\d{2}:\d{2}\s+(.+)$", line)
        if m:
            entries.append((m.group(2), int(m.group(1))))
            total += int(m.group(1))
    return True, entries, total


# Saubere Kategorien für ZIPs: Pfade relativ zur ZIP-Wurzel, "expand" = einziger
# aufklappbarer Unterordner (ohne expand = Bündel aus mehreren Pfaden).
ZIP_CATEGORIES = {
    "hermes": [
        {"icon": "🧠", "title": "Erinnerungen", "desc": "TencentDB + interne Hermes-Erinnerung an einem Ort",
         "paths": ["tencentdb/", "memories/"], "catalog": "tencentdb"},
        {"icon": "💬", "title": "Sessions", "desc": "Gesprächsverlauf nach Projekt",
         "paths": ["sessions/"], "catalog": "sessions"},
        {"icon": "📚", "title": "Skills", "desc": "Fähigkeiten & Anleitungen nach Kategorie",
         "paths": ["skills/"], "catalog": "skills"},
        {"icon": "🔌", "title": "Plugins", "desc": "Erweiterungen",
         "paths": ["plugins/"], "catalog": "plugins"},
        {"icon": "⏰", "title": "Geplante Aufgaben", "desc": "Cronjobs",
         "paths": ["cron/"], "catalog": "cron"},
        {"icon": "⚙️", "title": "Systemdaten", "desc": "Datenbanken, Cache & Protokolle",
         "paths": ["state.db", "kanban.db", "projects.db", "auth.lock",
                   "cache/", "logs/", ".curator_backups/"], "catalog": "systemdaten"},
    ],
    "webui": [
        {"icon": "🌐", "title": "WebUI", "desc": "Quellcode + Config",
         "paths": ["hermes-webui/"], "expand": "hermes-webui/"},
    ],
    "system": [
        {"icon": "🧠", "title": "Hermes", "desc": "Alles Hermes-Eigene: Skripte, Dienste, Gateway, Patches, Geheimnisse",
         "paths": ["systemd-user/", "scripts/", "local-bin/", "memorycore-local/",
                   "tdai-gateway.yaml", "secrets/"], "catalog": "hermes"},
        {"icon": "⚙️", "title": "PC-Dienste & Skripte", "desc": "Nobara-System: Startprogramme & eigene Skripte (ohne Hermes)",
         "paths": ["systemd-user/", "scripts/", "local-bin/"], "catalog": "dienste"},
        {"icon": "🔑", "title": "Zugangsdaten", "desc": "SSH-Schlüssel — ohne diese kein GitHub-Zugang",
         "paths": ["ssh/"], "catalog": "zugang"},
        {"icon": "🖥️", "title": "Desktop & Config", "desc": "Startmenü-Einträge, KDE-Einstellungen & App-Configs",
         "paths": ["kde/", "nextcloud-client/", "configs/", "applications/"], "catalog": "desktop"},
        {"icon": "📋", "title": "Installierte Programme (Listen)", "desc": "Alle installierten Flatpaks & System-Pakete — einzeln nachinstallieren",
         "paths": ["flatpak-list.txt", "dnf-userinstalled.txt"], "catalog": "listen"},
        {"icon": "🌐", "title": "Browser", "desc": "Firefox-Profile & Schlüsseldateien",
         "paths": ["browser/"], "catalog": "browser"},
        {"icon": "📝", "title": "Obsidian", "desc": "App-Einstellungen & Addons",
         "paths": ["obsidian/"], "catalog": "obsidian"},
    ],
}


def scan_zips(kind):
    rx = ZIP_RES[kind]
    items = []
    try:
        for name in sorted(os.listdir(BACKUP_DIR), reverse=True):
            if not rx.match(name):
                continue
            p = os.path.join(BACKUP_DIR, name)
            try:
                st = os.stat(p)
            except OSError:
                continue
            items.append({"name": name, "path": p, "size": st.st_size,
                          "mtime": datetime.fromtimestamp(st.st_mtime)})
    except FileNotFoundError:
        pass
    return items[:MAX_BACKUPS]


def safe_rel(rel):
    """Relativer Pfad ohne `..`, ohne absoluten Pfad, ohne leere Teile."""
    if not rel or os.path.isabs(rel) or ".." in rel.split("/"):
        return False
    return all(part not in ("", ".") for part in rel.split("/"))


# ---------- Job-System ----------

def _append_line(text):
    with _job_lock:
        _job["lines"].append(text)
        del _job["lines"][:-500]


def job_note(msg):
    _append_line(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")


def run_cmd_stream(cmd, dry_run=False, stdin_data=None):
    if dry_run:
        job_note(f"DRY-RUN: würde ausführen: {' '.join(cmd)}")
        return 0
    job_note("» " + " ".join(cmd))
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE if stdin_data else None,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    if stdin_data and proc.stdin is not None:
        try:
            proc.stdin.write(stdin_data + "\n")
            proc.stdin.close()
        except Exception:
            pass
    if proc.stdout is not None:
        buf = ""
        while True:
            chunk = proc.stdout.read(4096)
            if not chunk:
                break
            buf += chunk
            parts = re.split(r"[\r\n]+", buf)
            buf = parts.pop()
            for part in parts:
                if part.strip():
                    _append_line(part.rstrip())
        if buf.strip():
            _append_line(buf.rstrip())
    return proc.wait()


def job_start(kind, target):
    with _job_lock:
        if _job["running"]:
            return False
        _job.update(running=True, kind=kind, target=target, lines=[], done=None, ok=None)
    return True


def job_finish(ok):
    with _job_lock:
        _job["running"] = False
        _job["done"] = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
        _job["ok"] = ok
        lines = list(_job["lines"])
        kind, target = _job.get("kind", "job"), _job.get("target", "")
    try:
        log_dir = os.path.join(HOME, ".backup-suite-logs")
        os.makedirs(log_dir, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(target))[:60] or "job"
        with open(os.path.join(log_dir, f"{stamp}-{safe}.log"), "w") as fh:
            fh.write(f"# {kind} — {target} — {datetime.now().isoformat()}\n")
            fh.write("\n".join(lines) + "\n")
    except Exception:
        pass


def safety_snapshot(dry_run=False):
    if dry_run:
        job_note("DRY-RUN: würde Sicherheits-Snapshot der state.db anlegen")
        return
    if os.path.exists(STATE_DB):
        os.makedirs(SNAPSHOT_DIR, exist_ok=True)
        snap = os.path.join(SNAPSHOT_DIR,
                            "state.db.pre-restore-" + datetime.now().strftime("%d.%m.%Y_%H-%M-%S"))
        shutil.copy2(STATE_DB, snap)
        job_note(f"Sicherheits-Snapshot: {snap}")
    else:
        job_note("Keine state.db gefunden — Snapshot übersprungen.")


# ---------- Prüfung ----------

def run_check(dry_run=False):
    ok = True
    job_note("=== Prüfung gestartet (ohne Hermes) ===")
    for kind, label in (("hermes", "Hermes-Backup"), ("webui", "WebUI-Backup"),
                        ("system", "System-Backup")):
        items = scan_zips(kind)
        if not items:
            job_note(f"FEHLER: {label}: keine Versionen in {BACKUP_DIR}")
            ok = False
            continue
        newest = items[0]
        good = zip_ok(newest["path"])
        job_note(f"{'OK' if good else 'FEHLER'}: {label}: {len(items)} Versionen, "
                 f"neueste {newest['name']} ({human_size(newest['size'])}) "
                 f"— Integrität {'intakt' if good else 'BESCHÄDIGT'}")
        if not good:
            ok = False
        if kind == "system":
            _, entries, _ = zip_listing(newest["path"])
            names = {e[0] for e in entries}
            if "flatpak-list.txt" not in names or "dnf-userinstalled.txt" not in names:
                job_note("HINWEIS: System-ZIP enthält keine Flatpak-/DNF-Listen")
    for t in SYNC_TARGETS:
        if not os.path.isdir(t["src"]):
            job_note(f"FEHLER: {t['name']}: Ziel fehlt ({t['src']})")
            ok = False
            continue
        job_note(f"OK: {t['name']}: {disk_size(t['src'])} in {t['src']}")
    for p in PROGRAMS:
        try:
            job_note(f"INFO: Programm {p['name']}: {p['status']()}")
        except Exception as exc:  # noqa: BLE001
            job_note(f"INFO: Programm {p['name']}: Status unbekannt ({exc})")
    if os.path.isdir(MIRROR_DIR):
        n = len([f for f in os.listdir(MIRROR_DIR) if f.startswith("hermes-") and f.endswith(".zip")])
        job_note(f"OK: Zweitkopie: {n} ZIPs auf der zweiten Platte")
    else:
        job_note("HINWEIS: Zweite Platte nicht gemountet — Zweitkopie nicht prüfbar")
    job_note(f"=== Prüfung {'bestanden' if ok else 'mit Fehlern'} ===")
    notify("Backup Suite", f"Prüfung {'bestanden' if ok else 'mit Fehlern'}")
    return ok


# ---------- Wiederherstellung ----------

def restore_sync_category(key, dry_run=False):
    """Ober-Kategorie komplett: alle Ziele der Kategorie nacheinander."""
    cat = next((c for c in SYNC_CATEGORIES if c["key"] == key), None)
    if not cat:
        job_note(f"FEHLER: Unbekannte Kategorie: {key}")
        return False
    job_note(f"Ober-Kategorie: {cat['title']} ({len(cat['members'])} Ziele)")
    ok = True
    for member_key in cat["members"]:
        t = TARGET_BY_KEY.get(member_key)
        if not t:
            job_note(f"  übersprungen: {member_key} (unbekannt)")
            continue
        if not restore_sync_target(t, dry_run):
            ok = False
    return ok


def _flatpak_installed(app_id):
    try:
        return subprocess.run(["flatpak", "info", app_id],
                              capture_output=True, timeout=15).returncode == 0
    except Exception:
        return False


def _amethyst_installed():
    return (_flatpak_installed("io.github.Amethyst.ModManager")
            or os.path.isfile(os.path.join(HOME, "AppImages", "amethyst_mod_manager.appimage")))


def _steam_installed():
    return (_flatpak_installed("com.valvesoftware.Steam")
            or os.path.isdir(os.path.join(HOME, ".local", "share", "Steam"))
            or shutil.which("steam") is not None)


def _mailcraft_installed():
    return (shutil.which("mailcraft") is not None
            or os.path.isdir(os.path.join(HOME, ".local", "share", "mailcraft")))


# Sync-Ziel -> (Anzeigename, Prüf-Funktion, Install-Hinweis, hart?)
SYNC_DEPS = {
    "amethyst-config": ("Amethyst (Mod-Manager)", _amethyst_installed,
                        "flatpak install -y io.github.Amethyst.ModManager  — oder AppImage aus Nextcloud/appimages/ nach ~/AppImages/ kopieren", True),
    "amethyst-share": ("Amethyst (Mod-Manager)", _amethyst_installed,
                       "flatpak install -y io.github.Amethyst.ModManager  — oder AppImage aus Nextcloud/appimages/ nach ~/AppImages/ kopieren", True),
    "amethyst-flatpak": ("Amethyst (Mod-Manager)", _amethyst_installed,
                         "flatpak install -y io.github.Amethyst.ModManager", True),
    "games": ("Amethyst (Mod-Manager)", _amethyst_installed,
              "flatpak install -y io.github.Amethyst.ModManager  — oder AppImage aus Nextcloud/appimages/ nach ~/AppImages/ kopieren", True),
    "prism": ("Prism Launcher", lambda: _flatpak_installed("org.prismlauncher.PrismLauncher"),
              "flatpak install -y org.prismlauncher.PrismLauncher", True),
    "obsidian-vault": ("Obsidian", lambda: _flatpak_installed("md.obsidian.Obsidian"),
                       "flatpak install -y md.obsidian.Obsidian", True),
    "steam": ("Steam", _steam_installed,
              "Steam installieren: flatpak install -y com.valvesoftware.Steam", False),
    "mailcraft-files": ("Mailcraft", _mailcraft_installed,
                        "Mailcraft installieren (siehe Wiederherstellung, Stufe 08)", False),
    "mailcraft-share": ("Mailcraft", _mailcraft_installed,
                        "Mailcraft installieren (siehe Wiederherstellung, Stufe 08)", False),
    "flatpak-data": ("Flatpak", lambda: shutil.which("flatpak") is not None,
                     "Flatpak installieren: dnf install -y flatpak", False),
}


def check_dependency(name, ok, hint, hard=True, dry_run=False):
    """Abhängigkeit prüfen und ins Job-Log schreiben. Bei hartem Fehler und
    echtem Lauf: False (Restore abbrechen)."""
    if ok:
        job_note(f"Prüfung: {name} — ✓ installiert")
        return True
    job_note(f"Prüfung: {name} — ❌ NICHT installiert")
    job_note(f"  Installieren mit: {hint}")
    if hard and not dry_run:
        job_note(f"  ABBRUCH: {name} fehlt — Restore abgebrochen")
        return False
    return True


def restore_sync_target(t, dry_run=False):
    job_note(f"— {t['name']}: {t['src']} → {t['dst']}")
    dep = SYNC_DEPS.get(t["key"])
    if dep:
        if not check_dependency(dep[0], dep[1](), dep[2], dep[3], dry_run):
            return False
    if t["flags"] == ["SPECIAL"]:
        return restore_flatpak_data(dry_run)
    if not os.path.isdir(t["src"]):
        job_note(f"  übersprungen: Quelle fehlt ({t['src']})")
        return True
    os.makedirs(t["dst"], exist_ok=True)
    return run_cmd_stream(["rsync", "-a", "--progress", *t["flags"],
                           t["src"] + "/", t["dst"] + "/"], dry_run) == 0


def restore_flatpak_app(app, dry_run=False):
    """Einzelne Flatpak-App nach Prüfung wiederherstellen (Verdikt-Logik)."""
    app_dir = os.path.join(NC, "flatpak-data", app)
    if not os.path.isdir(app_dir):
        job_note(f"  übersprungen: {app} (Backup fehlt)")
        return True
    count = file_count(app_dir)
    if not count:
        job_note(f"  skip: {app} (Backup leer)")
        return True
    try:
        installed = set(subprocess.run(
            ["flatpak", "list", "--app", "--columns=application"],
            capture_output=True, text=True, timeout=30).stdout.split())
    except Exception:
        installed = None
    if installed is not None and app not in installed:
        job_note(f"  skip: {app} (Flatpak nicht installiert)")
        return True
    local = os.path.join(HOME, ".var", "app", app)
    if os.path.isdir(local) and os.listdir(local):
        job_note(f"  WARNUNG: {app} — lokale Daten vorhanden, nicht überschrieben")
        return True
    job_note(f"  restore: {app}")
    return run_cmd_stream(["rsync", "-a", "--progress", app_dir + "/", local + "/"],
                          dry_run) == 0


def restore_flatpak_data(dry_run=False):
    src = os.path.join(NC, "flatpak-data")
    if not os.path.isdir(src):
        job_note("  übersprungen: Flatpak-Kopie fehlt")
        return True
    ok = True
    for app in sorted(os.listdir(src)):
        if os.path.isdir(os.path.join(src, app)) and not restore_flatpak_app(app, dry_run):
            ok = False
    return ok


def restore_sync_subdirs(t, subdirs, dry_run=False):
    """Nur die ausgewählten Unterordner eines Sync-Ziels zurückspielen."""
    job_note(f"— {t['name']} (nur Unterordner): {t['src']} → {t['dst']}")
    dep = SYNC_DEPS.get(t["key"])
    if dep and not check_dependency(dep[0], dep[1](), dep[2], dep[3], dry_run):
        return False
    if t["flags"] == ["SPECIAL"]:
        ok = True
        for sub in subdirs:
            if safe_rel(sub) and not restore_flatpak_app(sub, dry_run):
                ok = False
        return ok
    ok = True
    for sub in subdirs:
        if not safe_rel(sub):
            job_note(f"  übersprungen: ungültiger Pfad {sub!r}")
            ok = False
            continue
        src = os.path.join(t["src"], sub)
        dst = os.path.join(t["dst"], sub)
        if os.path.isfile(src):
            job_note(f"  Datei: {sub}")
            if not dry_run:
                try:
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.copy2(src, dst)
                except OSError as exc:
                    job_note(f"  FEHLER beim Kopieren von {sub}: {exc}")
                    ok = False
            continue
        if not os.path.isdir(src):
            job_note(f"  übersprungen: {sub} (Quelle fehlt)")
            continue
        job_note(f"  {sub}")
        os.makedirs(dst, exist_ok=True)
        if run_cmd_stream(["rsync", "-a", "--progress", src + "/", dst + "/"], dry_run) != 0:
            ok = False
    return ok


def system_dest(rel):
    """Zielpfad für einen Eintrag im System-ZIP (None = kein Ziel)."""
    if rel == "tdai-gateway.yaml":
        return os.path.join(MEMORYCORE_DIR, "tdai-gateway.yaml") if os.path.isdir(MEMORYCORE_DIR) else None
    if rel in ("flatpak-list.txt", "dnf-userinstalled.txt"):
        return None
    for prefix, base in (("systemd-user/", os.path.join(HOME, ".config", "systemd", "user")),
                         ("scripts/", HOME),
                         ("local-bin/", os.path.join(HOME, ".local", "bin")),
                         ("configs/lsfg-vk/", os.path.join(HOME, ".config", "lsfg-vk")),
                         ("configs/liquidframes/", os.path.join(HOME, ".config", "liquidframes")),
                         ("applications/", os.path.join(HOME, ".local", "share", "applications")),
                         ("ssh/", os.path.join(HOME, ".ssh")),
                         ("kde/", os.path.join(HOME, ".config")),
                         ("nextcloud-client/", os.path.join(HOME, ".config", "Nextcloud")),
                         ("obsidian/", os.path.join(HOME, ".var", "app", "md.obsidian.Obsidian", "config", "obsidian")),
                         ("memorycore-local/", MEMORYCORE_DIR)):
        if rel.startswith(prefix):
            if prefix == "memorycore-local/" and not os.path.isdir(MEMORYCORE_DIR):
                return None
            return os.path.join(base, rel[len(prefix):])
    if rel.startswith("browser/"):
        parts = rel.split("/", 2)
        if len(parts) >= 2:
            return os.path.join(HOME, ".mozilla", "firefox", parts[1],
                                parts[2] if len(parts) > 2 else "")
    if rel == "secrets/hermes.env":
        return os.path.join(HOME, ".hermes", ".env")
    return None


def copy_selected(stage, kind, selected, dry_run=False):
    """Ausgewählte ZIP-Einträge (Dateien/Ordner) aus dem Staging-Ordner kopieren."""
    ok = True
    for rel in selected:
        src = os.path.join(stage, rel.rstrip("/"))
        if kind == "hermes":
            dst = os.path.join(HOME, ".hermes", rel.rstrip("/"))
        elif kind == "webui":
            dst = os.path.join(HOME, rel.rstrip("/"))
        elif kind == "system":
            dst = system_dest(rel.rstrip("/"))
            if dst is None:
                job_note(f"  übersprungen: {rel} (nur Liste / kein Ziel)")
                continue
        else:
            return False
        if not os.path.exists(src):
            job_note(f"  übersprungen: {rel} (nicht entpackt)")
            continue
        job_note(f"  {rel} → {dst}")
        if dry_run:
            continue
        try:
            if os.path.isdir(src):
                shutil.copytree(src, dst, dirs_exist_ok=True)
            else:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(src, dst)
        except OSError as exc:
            job_note(f"  FEHLER beim Kopieren von {rel}: {exc}")
            ok = False
    if kind == "system" and not dry_run:
        key = os.path.join(HOME, ".ssh", "id_ed25519")
        if os.path.isfile(key):
            os.chmod(key, 0o600)
        subprocess.run(["systemctl", "--user", "daemon-reload"],
                       capture_output=True, timeout=30)
    return ok


def restore_zip_files(path, kind, selected, dry_run=False):
    """Nur die ausgewählten Einträge eines ZIPs wiederherstellen."""
    job_note(f"Backup gefunden: {os.path.basename(path)}")
    if kind == "hermes" and not check_dependency(
            "Hermes",
            shutil.which("hermes") is not None and os.path.isdir(os.path.join(HOME, ".hermes")),
            "Hermes installieren (siehe Wiederherstellung, Stufen 01–02)", True, dry_run):
        return False
    job_note(f"— {kind}-ZIP (Auswahl): {len(selected)} Einträge")
    job_note(f"Gesamt: {len(selected)} Einträge")
    job_note("Daten werden kopiert …")
    ok, entries, _ = zip_listing(path)
    if not ok:
        job_note("  FEHLER: ZIP beschädigt")
        return False
    valid = {e[0] for e in entries}
    checked = []
    for rel in selected:
        if rel in valid:
            checked.append(rel)
        elif rel.endswith("/") and any(e.startswith(rel) for e in valid):
            checked.append(rel)
        else:
            job_note(f"  übersprungen: {rel} (nicht im ZIP)")
    if not checked:
        job_note("  Keine gültigen Einträge ausgewählt")
        return False
    stage = tempfile.mkdtemp(prefix="backup-suite-restore-")
    try:
        if run_cmd_stream(["unzip", "-o", path, "-d", stage, *checked],
                          dry_run) != 0:
            return False
        return copy_selected(stage, kind, checked, dry_run)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def restore_system_zip(path, dry_run=False):
    job_note(f"— System-ZIP: {os.path.basename(path)}")
    ok, entries, _ = zip_listing(path)
    if not ok:
        job_note("  FEHLER: ZIP beschädigt")
        return False
    return restore_zip_files(path, "system", [e[0] for e in entries], dry_run)


def restore_webui_zip(path, dry_run=False):
    job_note(f"— WebUI-ZIP: {os.path.basename(path)}")
    ok, entries, _ = zip_listing(path)
    if not ok:
        job_note("  FEHLER: ZIP beschädigt")
        return False
    return restore_zip_files(path, "webui", [e[0] for e in entries], dry_run)


def restore_hermes_backup(path, dry_run=False):
    job_note(f"— Hermes-Backup: {os.path.basename(path)}")
    if not shutil.which("hermes"):
        job_note("  Hermes-Binary nicht gefunden — Schritt übersprungen (Suite läuft ohne Hermes).")
        return True
    safety_snapshot(dry_run)
    if run_cmd_stream(["hermes", "import", path, "--force"], dry_run) != 0:
        return False
    return run_cmd_stream(["hermes", "gateway", "restart"], dry_run) == 0


def run_restore_all(dry_run=False):
    ok = True
    job_note("=== Wiederherstellung gestartet"
             + (" (DRY-RUN — keine Schreibzugriffe)" if dry_run else "") + " ===")
    for t in SYNC_TARGETS:
        if not restore_sync_target(t, dry_run):
            ok = False
    for kind, fn in (("system", restore_system_zip), ("webui", restore_webui_zip)):
        items = scan_zips(kind)
        if items:
            if not fn(items[0]["path"], dry_run):
                ok = False
        else:
            job_note(f"  {kind}: keine Version vorhanden — übersprungen")
    items = scan_zips("hermes")
    if items:
        if not restore_hermes_backup(items[0]["path"], dry_run):
            ok = False
    else:
        job_note("  Hermes-Backup: keine Version vorhanden — übersprungen")
    job_note(f"=== Wiederherstellung {'abgeschlossen' if ok else 'mit Fehlern'} ===")
    notify("Backup Suite", f"Wiederherstellung {'abgeschlossen' if ok else 'mit Fehlern'}")
    return ok


# ---------- Wiederherstellung: Programme ----------

def restore_tencentdb(zip_path, dry_run=False):
    """TencentDB komplett: Daten aus dem Hermes-Backup, Gateway-Config &
    Code-Patches aus dem neuesten System-Backup — alles in einem Job."""
    job_note("TencentDB komplett: Daten aus Hermes-Backup")
    if not restore_zip_files(zip_path, "hermes", ["tencentdb/"], dry_run):
        return False
    try:
        sys_zips = sorted(f for f in os.listdir(BACKUP_DIR)
                          if f.startswith("hermes-system-") and f.endswith(".zip"))
    except OSError:
        sys_zips = []
    if not sys_zips:
        job_note("Kein System-Backup gefunden — Gateway & Patches übersprungen")
        return True
    job_note(f"TencentDB komplett: Gateway & Patches aus {sys_zips[-1]}")
    return restore_zip_files(os.path.join(BACKUP_DIR, sys_zips[-1]), "system",
                             ["tdai-gateway.yaml", "memorycore-local/"], dry_run)


def install_package(kind, name, dry_run=False, sudo_password=None):
    """Einzelnes Programm nachinstallieren (aus der Liste im System-Backup)."""
    if kind == "flatpak":
        job_note(f"Installiere Flatpak: {name}")
        return run_cmd_stream(["flatpak", "install", "-y", name], dry_run) == 0
    if kind == "dnf":
        job_note(f"Installiere Paket (Root): {name}")
        if dry_run:
            job_note(f"DRY-RUN: würde ausführen: sudo -S -p '' dnf install -y {name}")
            return True
        if not sudo_password:
            job_note("FEHLER: Root-Passwort fehlt — Installation abgebrochen")
            return False
        return run_cmd_stream(["sudo", "-S", "-p", "", "dnf", "install", "-y", name],
                              dry_run, stdin_data=sudo_password) == 0
    job_note(f"Unbekannter Install-Typ: {kind}")
    return False


def _dnf_install(packages, dry_run, sudo_password):
    """System-Paket per dnf nachinstallieren (braucht Root)."""
    if dry_run:
        job_note(f"  DRY-RUN: würde ausführen: sudo -S -p '' dnf install -y {' '.join(packages)}")
        return True
    if not sudo_password:
        job_note(f"  FEHLER: Root-Passwort fehlt — 'dnf install {' '.join(packages)}' nicht möglich.")
        job_note("  Bitte manuell installieren (Root) oder Passwort-Dialog nutzen.")
        return False
    return run_cmd_stream(["sudo", "-S", "-p", "", "dnf", "install", "-y"] + packages,
                          dry_run, stdin_data=sudo_password) == 0


def ensure_python_pip(dry_run=False, sudo_password=None):
    """Abhängigkeit: python3 + pip (pip gehört zu Python — wird geprüft und ggf. installiert)."""
    if not _cmd_ok(["python3", "--version"]):
        job_note("  Abhängigkeit: python3 fehlt — installiere …")
        return _dnf_install(["python3"], dry_run, sudo_password)
    if _cmd_ok(["python3", "-m", "pip", "--version"]):
        job_note("  Abhängigkeit: python3 + pip ✓")
        return True
    job_note("  Abhängigkeit: pip fehlt — installiere (ensurepip, ohne Root) …")
    if run_cmd_stream(["python3", "-m", "ensurepip", "--default-pip", "--user"], dry_run) == 0:
        return _cmd_ok(["python3", "-m", "pip", "--version"]) or dry_run
    job_note("  ensurepip ohne Root fehlgeschlagen — versuche dnf (Root) …")
    return _dnf_install(["python3-pip"], dry_run, sudo_password)


def ensure_venv(dry_run=False, sudo_password=None):
    """Abhängigkeit: venv-Modul (python3-venv) für virtuelle Umgebungen."""
    if _cmd_ok(["python3", "-c", "import venv, ensurepip"]):
        job_note("  Abhängigkeit: venv-Modul ✓")
        return True
    job_note("  Abhängigkeit: venv-Modul fehlt — installiere python3-venv …")
    return _dnf_install(["python3-venv"], dry_run, sudo_password)


def ensure_git(dry_run=False, sudo_password=None):
    if _cmd_ok(["git", "--version"]):
        job_note("  Abhängigkeit: git ✓")
        return True
    job_note("  Abhängigkeit: git fehlt — installiere …")
    return _dnf_install(["git"], dry_run, sudo_password)


def ensure_docker(dry_run=False, sudo_password=None):
    if _cmd_ok(["docker", "--version"]):
        job_note("  Abhängigkeit: docker ✓")
        return True
    job_note("  Abhängigkeit: docker fehlt — installiere …")
    if not _dnf_install(["docker"], dry_run, sudo_password):
        return False
    job_note("  Hinweis: Docker-Daemon danach noch aktivieren (systemctl enable --now docker).")
    return True


def ensure_flatpak(dry_run=False, sudo_password=None):
    if _cmd_ok(["flatpak", "--version"]):
        job_note("  Abhängigkeit: flatpak ✓")
        return True
    job_note("  Abhängigkeit: flatpak fehlt — installiere …")
    return _dnf_install(["flatpak"], dry_run, sudo_password)


def install_program(key, dry_run=False, sudo_password=None, update=False):
    """Programm FRISCH aus dem Internet installieren (13b). Keine alten Pakete."""
    job_note(f"— Frisch installieren: {key}")
    if key == "hermes":
        if not ensure_python_pip(dry_run, sudo_password):
            return False
        installed = bool(shutil.which("hermes"))
        if installed and not update:
            job_note("  Hermes ist installiert — keine Installation nötig (Update nur per Schalter).")
            return True
        if installed and update:
            job_note("  Hermes-Update (neueste Version)…")
            if run_cmd_stream(["hermes", "update", "--yes"], dry_run) != 0:
                return False
        else:
            job_note("  Hermes fehlt — installiere neueste Version (pip)…")
            if run_cmd_stream(["python3", "-m", "pip", "install", "--user", "hermes-agent"],
                              dry_run) != 0:
                return False
        job_note("  Desktop-App nachziehen…")
        return run_cmd_stream(["hermes", "desktop", "--build-only"], dry_run) == 0
    if key == "ktquant":
        if not ensure_docker(dry_run, sudo_password):
            return False
        if _cmd_ok(["docker", "image", "inspect", "stilldeadcode/radiance:2.13.0"]):
            job_note("  Docker-Image 2.13.0 vorhanden — nichts zu tun.")
            return True
        job_note("  Ziehe stilldeadcode/radiance:2.13.0 (neueste bekannte Version)…")
        return run_cmd_stream(["docker", "pull", "stilldeadcode/radiance:2.13.0"], dry_run) == 0
    if key == "corespread":
        if not (ensure_python_pip(dry_run, sudo_password) and ensure_venv(dry_run, sudo_password)):
            return False
        venv = os.path.join(HOME, ".local", "share", "corespread")
        if not os.path.isdir(venv):
            if run_cmd_stream(["python3", "-m", "venv", venv], dry_run) != 0:
                return False
        if not os.path.isdir(CORESPREAD_DIR):
            job_note("  Projektordner fehlt (Nextcloud-Sync noch nicht fertig?)")
            return False
        return run_cmd_stream([os.path.join(venv, "bin", "pip"), "install", CORESPREAD_DIR],
                              dry_run) == 0
    if key == "chatterbox":
        if not (ensure_python_pip(dry_run, sudo_password) and ensure_venv(dry_run, sudo_password)
                and ensure_git(dry_run, sudo_password)):
            return False
        base = os.path.join(HOME, "Werkbank", "chatterbox-tts")
        repo = os.path.join(base, "server-repo")
        if not os.path.isdir(repo):
            if run_cmd_stream(["git", "clone", "https://github.com/devnen/Chatterbox-TTS-Server.git", repo],
                              dry_run) != 0:
                return False
        venv = os.path.join(base, ".venv")
        if not os.path.isdir(venv):
            if run_cmd_stream(["python3", "-m", "venv", venv], dry_run) != 0:
                return False
        req = os.path.join(repo, "requirements.txt")
        if os.path.isfile(req):
            return run_cmd_stream([os.path.join(venv, "bin", "pip"), "install", "-r", req],
                                  dry_run) == 0
        job_note("  Keine requirements.txt — nur Clone + venv angelegt")
        return True
    if key == "esphome":
        if not (ensure_python_pip(dry_run, sudo_password) and ensure_venv(dry_run, sudo_password)):
            return False
        venv = os.path.join(HOME, ".local", "share", "esphome-venv")
        if not os.path.isdir(venv):
            if run_cmd_stream(["python3", "-m", "venv", venv], dry_run) != 0:
                return False
        return run_cmd_stream([os.path.join(venv, "bin", "pip"), "install", "esphome"],
                              dry_run) == 0
    if key == "camofox":
        if not ensure_python_pip(dry_run, sudo_password):
            return False
        return run_cmd_stream(["python3", "-m", "pip", "install", "camoufox"], dry_run) == 0
    if key in ("amethyst", "prism", "obsidian"):
        if not ensure_flatpak(dry_run, sudo_password):
            return False
        flatpak_id = {"amethyst": "io.github.Amethyst.ModManager",
                      "prism": "org.prismlauncher.PrismLauncher",
                      "obsidian": "md.obsidian.Obsidian"}[key]
        if _flatpak_installed(flatpak_id):
            job_note(f"  Flatpak {flatpak_id} vorhanden — nichts zu tun.")
            return True
        job_note(f"  Flatpak installieren: {flatpak_id}")
        return run_cmd_stream(["flatpak", "install", "-y", flatpak_id], dry_run) == 0
    if key == "appimages":
        job_note("  AppImages sind tragbar: Die Datei IST das Programm — Daten-Restore kopiert sie.")
        return True
    job_note(f"  Unbekanntes Programm: {key}")
    return False


def restore_program_data(key, dry_run=False):
    """Nur NUTZERDATEN wiederherstellen (13b). Keine Programmdateien, keine alten Pakete."""
    job_note(f"— Daten wiederherstellen: {key}")
    if key == "hermes":
        items = scan_zips("hermes")
        if not items:
            job_note("  Kein Hermes-Backup gefunden.")
            return False
        return restore_hermes_backup(items[0]["path"], dry_run)
    if key == "ktquant":
        items = scan_zips("system")
        if not items:
            job_note("  Kein System-ZIP — Start-Skripte fehlen.")
            return False
        return restore_zip_files(items[0]["path"], "system",
                                 ["local-bin/ktquant-m470-start", "local-bin/ktquant-m470-stop",
                                  "local-bin/ktquant-switch", "local-bin/ktquant-update"], dry_run)
    if key == "camofox":
        items = scan_zips("system")
        if not items:
            job_note("  Kein System-ZIP — camofox_search muss manuell kommen")
            return True
        return restore_zip_files(items[0]["path"], "system", ["local-bin/camofox_search"], dry_run)
    if key == "amethyst":
        ok = True
        for tkey in ("amethyst-config", "amethyst-share", "amethyst-flatpak", "games"):
            ok = restore_sync_target(TARGET_BY_KEY[tkey], dry_run) and ok
        return ok
    if key == "prism":
        return restore_sync_target(TARGET_BY_KEY["prism"], dry_run)
    if key == "obsidian":
        ok = restore_sync_target(TARGET_BY_KEY["obsidian-vault"], dry_run)
        items = scan_zips("system")
        if items:
            ok = restore_zip_files(items[0]["path"], "system", ["obsidian/"], dry_run) and ok
        return ok
    if key == "appimages":
        return restore_sync_target(TARGET_BY_KEY["appimages"], dry_run)
    if key in ("corespread", "chatterbox", "esphome"):
        job_note("  Projektordner liegt live in der Nextcloud (Werkbank) — kein separater Daten-Restore nötig.")
        return True
    job_note(f"  Unbekanntes Programm: {key}")
    return False


def restore_program(key, dry_run=False):
    """Kombiniert (Altpfad): erst frisch installieren, dann nur Daten."""
    return install_program(key, dry_run) and restore_program_data(key, dry_run)


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, indent=2), "application/json; charset=utf-8")

    def do_GET(self):
        route = urlparse(self.path).path
        if route == "/api/ping":
            self._send(200, "pong", "text/plain; charset=utf-8")
        elif route == "/api/job":
            with _job_lock:
                self._json(200, dict(_job))
        elif route == "/api/detail":
            self._detail()
        elif route == "/api/catalog":
            self._catalog()
        elif route in ("/", "/index.html"):
            self._send(200, render_html())
        else:
            self._send(404, "Nicht gefunden", "text/plain; charset=utf-8")

    def _catalog(self):
        qs = parse_qs(urlparse(self.path).query)
        fname = qs.get("file", [""])[0]
        view = qs.get("view", [""])[0]
        if not fname or not re.match(r"^hermes-(backup|webui|system)-\d{2}\.\d{2}\.\d{4}_\d{2}:\d{2}\.zip$",
                                     fname) or view not in CATALOG_VIEWS:
            self._json(400, {"error": "Ungültige Anfrage"})
            return
        path = os.path.join(BACKUP_DIR, fname)
        if not os.path.isfile(path):
            self._json(404, {"error": "ZIP nicht gefunden"})
            return
        try:
            self._json(200, CATALOG_VIEWS[view](path))
        except Exception as exc:
            self._json(500, {"error": str(exc)})

    def _detail(self):
        qs = parse_qs(urlparse(self.path).query)
        kind = qs.get("kind", [""])[0]
        if kind == "zip":
            name = qs.get("file", [""])[0]
            for key, rx in ZIP_RES.items():
                if rx.match(name):
                    path = os.path.join(BACKUP_DIR, name)
                    if not os.path.isfile(path):
                        self._json(404, {"error": "Datei nicht gefunden"})
                        return
                    st = os.stat(path)
                    ok, entries, total = zip_listing(path)
                    prefix = qs.get("prefix", [""])[0]
                    if prefix and not prefix.endswith("/"):
                        prefix += "/"
                    subs, files = {}, []
                    for en, sz in entries:
                        if prefix:
                            if not en.startswith(prefix) or len(en) <= len(prefix):
                                continue
                            rest = en[len(prefix):]
                        else:
                            rest = en
                        if "/" in rest:
                            top = rest.split("/", 1)[0]
                            g = subs.setdefault(top, {"name": top, "count": 0, "bytes": 0})
                            g["count"] += 1
                            g["bytes"] += sz
                        else:
                            files.append({"name": rest, "path": en, "bytes": sz})
                    files.sort(key=lambda f: (re.search(r"\d{8}_\d{6}", f["name"]).group()
                                              if re.search(r"\d{8}_\d{6}", f["name"]) else "",
                                              f["name"]), reverse=True)
                    self._json(200, {
                        "kind": "zip", "type": key, "name": name, "prefix": prefix,
                        "size": st.st_size, "human": human_size(st.st_size),
                        "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%d.%m.%Y %H:%M"),
                        "integrity": ok, "count": len(entries),
                        "uncompressed": total,
                        "dirs": sorted(subs.values(), key=lambda g: -g["count"]),
                        "files": files[:300],
                    })
                    return
            self._json(400, {"error": "Unzulässiger Dateiname"})
            return
        if kind == "sync":
            t = TARGET_BY_KEY.get(qs.get("target", [""])[0])
            if not t:
                self._json(400, {"error": "Unbekanntes Ziel"})
                return
            prefix = qs.get("prefix", [""])[0].strip("/")
            if prefix and not safe_rel(prefix):
                self._json(400, {"error": "Ungültiger Pfad"})
                return
            base = os.path.join(t["src"], prefix) if prefix else t["src"]
            first = []
            if os.path.isdir(base):
                try:
                    for e in sorted(os.scandir(base), key=lambda x: x.name):
                        first.append({"name": e.name, "kind": "dir" if e.is_dir() else "file"})
                except OSError:
                    pass
            newest = newest_mtime(t["src"]) if os.path.isdir(t["src"]) else None
            self._json(200, {
                "kind": "sync", "key": t["key"], "name": t["name"], "prefix": prefix,
                "source": t["src"], "dest": t["dst"],
                "exists": os.path.isdir(t["src"]),
                "size": disk_size(t["src"]) if os.path.isdir(t["src"]) else "—",
                "count": file_count(t["src"]) if os.path.isdir(t["src"]) else None,
                "newest": newest.strftime("%d.%m.%Y %H:%M") if newest else "—",
                "first_level": first[:300]})
            return
        self._json(400, {"error": "kind fehlt (zip oder sync)"})

    def _start_job(self, kind, target, worker, dry_run=False):
        if not job_start(kind, target):
            self._json(409, {"error": "Es läuft bereits ein Job"})
            return
        notify("Backup Suite", f"{kind} gestartet: {target}")
        threading.Thread(target=self._run_worker,
                         args=(worker, dry_run), daemon=True).start()
        self._json(202, {"started": target, "kind": kind, "dry_run": dry_run})

    def _run_worker(self, worker, dry_run):
        try:
            ok = worker(dry_run)
        except Exception as exc:  # noqa: BLE001 — alles ins Job-Log
            job_note(f"FEHLER: {exc}")
            ok = False
        job_finish(ok)

    def do_POST(self):
        route = urlparse(self.path).path
        try:
            length = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            self._json(400, {"error": "Ungültige Anfrage"})
            return
        dry_run = bool(payload.get("dry_run", False))
        if route == "/api/check":
            self._start_job("Prüfung", "alle Quellen", run_check, dry_run)
        elif route == "/api/restore-all":
            self._start_job("Wiederherstellung", "alles", run_restore_all, dry_run)
        elif route == "/api/restore":
            name = str(payload.get("file", ""))
            if not ZIP_RES["hermes"].match(name):
                self._json(400, {"error": f"Unzulässiger Dateiname: {name!r}"})
                return
            path = os.path.join(BACKUP_DIR, name)
            if not os.path.isfile(path) or not zip_ok(path):
                self._json(400, {"error": "Datei fehlt oder ZIP beschädigt"})
                return
            self._start_job("Restore", name,
                            lambda d: restore_hermes_backup(path, d), dry_run)
        elif route == "/api/restore-zip":
            name = str(payload.get("file", ""))
            kind = "webui" if ZIP_RES["webui"].match(name) else \
                "system" if ZIP_RES["system"].match(name) else None
            if not kind:
                self._json(400, {"error": f"Unzulässiger Dateiname: {name!r}"})
                return
            path = os.path.join(BACKUP_DIR, name)
            if not os.path.isfile(path) or not zip_ok(path):
                self._json(400, {"error": "Datei fehlt oder ZIP beschädigt"})
                return
            fn = restore_webui_zip if kind == "webui" else restore_system_zip
            self._start_job("Restore", name, lambda d: fn(path, d), dry_run)
        elif route == "/api/restore-zip-files":
            name = str(payload.get("file", ""))
            kind = next((k for k, rx in ZIP_RES.items() if rx.match(name)), None)
            paths = [str(p) for p in payload.get("paths", []) if isinstance(p, str)]
            if not kind or not paths:
                self._json(400, {"error": "file oder paths fehlt"})
                return
            path = os.path.join(BACKUP_DIR, name)
            if not os.path.isfile(path) or not zip_ok(path):
                self._json(400, {"error": "Datei fehlt oder ZIP beschädigt"})
                return
            self._start_job("Restore (Auswahl)", name,
                            lambda d: restore_zip_files(path, kind, paths, d), dry_run)
        elif route == "/api/restore-sync-category":
            key = str(payload.get("category", ""))
            if key not in {c["key"] for c in SYNC_CATEGORIES}:
                self._json(400, {"error": "Unbekannte Kategorie"})
                return
            title = next(c["title"] for c in SYNC_CATEGORIES if c["key"] == key)
            self._start_job(f"{title} komplett wiederherstellen", title,
                            lambda d: restore_sync_category(key, d), dry_run)
        elif route == "/api/restore-sync":
            t = TARGET_BY_KEY.get(str(payload.get("target", "")))
            if not t:
                self._json(400, {"error": "Unbekanntes Ziel"})
                return
            self._start_job("Restore", t["name"],
                            lambda d: restore_sync_target(t, d), dry_run)
        elif route == "/api/restore-sync-subdirs":
            t = TARGET_BY_KEY.get(str(payload.get("target", "")))
            subdirs = [str(s) for s in payload.get("subdirs", []) if isinstance(s, str)]
            if not t or not subdirs:
                self._json(400, {"error": "target oder subdirs fehlt"})
                return
            self._start_job("Restore (Auswahl)", t["name"],
                            lambda d: restore_sync_subdirs(t, subdirs, d), dry_run)
        elif route == "/api/restore-tencentdb":
            name = str(payload.get("file", ""))
            if not ZIP_RES["hermes"].match(name) or not os.path.isfile(os.path.join(BACKUP_DIR, name)):
                self._json(400, {"error": "Ungültiges Hermes-Backup"})
                return
            self._start_job("TencentDB komplett wiederherstellen", name,
                            lambda d: restore_tencentdb(os.path.join(BACKUP_DIR, name), d), dry_run)
        elif route == "/api/install-package":
            kind = str(payload.get("kind", ""))
            name = str(payload.get("name", ""))
            sudo_password = payload.get("sudo_password")
            if kind not in ("flatpak", "dnf") or not re.match(r"^[\w.\-:@]+$", name):
                self._json(400, {"error": "Ungültiges Paket"})
                return
            self._start_job("Programm installieren", name,
                            lambda d: install_package(kind, name, d,
                                                      sudo_password if isinstance(sudo_password, str) else None),
                            dry_run)
        elif route == "/api/restore-program":
            key = str(payload.get("program", ""))
            if key not in PROGRAM_BY_KEY:
                self._json(400, {"error": f"Unbekanntes Programm: {key!r}"})
                return
            self._start_job("Programm-Restore", PROGRAM_BY_KEY[key]["name"],
                            lambda d: restore_program(key, d), dry_run)
        elif route == "/api/install-program":
            key = str(payload.get("program", ""))
            if key not in PROGRAM_BY_KEY:
                self._json(400, {"error": f"Unbekanntes Programm: {key!r}"})
                return
            sudo_password = payload.get("sudo_password")
            update = bool(payload.get("update", False))
            self._start_job("Programm frisch installieren", PROGRAM_BY_KEY[key]["name"],
                            lambda d: install_program(key, d,
                                                      sudo_password if isinstance(sudo_password, str) else None,
                                                      update), dry_run)
        elif route == "/api/restore-program-data":
            key = str(payload.get("program", ""))
            if key not in PROGRAM_BY_KEY:
                self._json(400, {"error": f"Unbekanntes Programm: {key!r}"})
                return
            self._start_job("Daten wiederherstellen", PROGRAM_BY_KEY[key]["name"],
                            lambda d: restore_program_data(key, d), dry_run)
        else:
            self._json(404, {"error": "Nicht gefunden"})

    def log_message(self, *args):
        pass


PAGE_TEMPLATE = """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Backup Suite</title>
<style>
  :root {{ color-scheme: dark; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; padding: 24px; font-family: system-ui, sans-serif;
         background: #000; color: #e8eaed; }}
  header .brand {{ display: flex; align-items: center; gap: 12px; margin-bottom: 4px; }}
  header .brand .logo {{ font-size: 30px; }}
  header h1 {{ margin: 0; font-size: 22px; }}
  header .sub {{ color: #9aa0a6; font-size: 13px; margin-bottom: 14px; }}
  .chips {{ display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 20px; }}
  .chip {{ background: #000; border: 1px solid #2a2a2a; border-radius: 999px;
          padding: 5px 12px; font-size: 12px; color: #c9ced4; }}
  .chip b {{ color: #6fd08c; }}
  .actions {{ display: flex; gap: 10px; align-items: center; margin-bottom: 20px;
              flex-wrap: wrap; }}
  .btn {{ background: #000; color: #e8eaed; border: 1px solid #3a3f47;
         border-radius: 8px; padding: 9px 16px; font-size: 14px; font-weight: 600;
         cursor: pointer; }}
  .btn:hover:not(:disabled) {{ border-color: #9aa0a6; }}
  .btn.primary {{ background: #1d4d2e; border-color: #2d7a45; }}
  .btn.danger {{ background: #4d1d1d; border-color: #7a2d2d; }}
  .btn:disabled {{ opacity: .45; cursor: not-allowed; }}
  .btn.small {{ padding: 5px 10px; font-size: 12px; }}
  details.section {{ background: #000; border: 1px solid #2a2a2a;
                    border-radius: 12px; margin-bottom: 12px; padding: 12px 16px; }}
  details.section > summary {{ cursor: pointer; font-weight: 600; font-size: 15px;
                              display: flex; align-items: center; gap: 8px; }}
  details.section > summary .meta {{ color: #9aa0a6; font-weight: 400; font-size: 12px; }}
  details.section > summary .badge {{ margin-left: auto; }}
  .badge {{ font-size: 11px; font-weight: 700; border-radius: 999px; padding: 3px 9px; }}
  .badge.ok {{ background: #1d4d2e; color: #9fe8b4; }}
  .badge.bad {{ background: #4d1d1d; color: #f2a6a0; }}
  .badge.mut {{ background: #1a1a1a; color: #9aa0a6; }}
  .row {{ display: flex; align-items: center; justify-content: space-between;
         gap: 12px; padding: 9px 0; border-top: 1px solid #1a1a1a; }}
  .row-main {{ display: flex; flex-direction: column; min-width: 0; }}
  .fname {{ font-weight: 600; font-size: 14px; word-break: break-all; }}
  .fmeta {{ color: #9aa0a6; font-size: 12px; margin-top: 2px; }}
  .row-btns {{ display: flex; gap: 8px; flex-shrink: 0; flex-wrap: wrap; }}
  #detail {{ background: #000; border: 1px solid #2a2a2a; border-radius: 12px;
            padding: 14px 16px; margin-bottom: 12px; }}
  .crumbs {{ display: flex; align-items: center; gap: 6px; flex-wrap: wrap;
            font-size: 14px; margin-bottom: 10px; }}
  .crumbs button {{ background: none; border: none; color: #8ab4f8; cursor: pointer;
                   font-size: 14px; padding: 2px 4px; }}
  .crumbs button:hover {{ text-decoration: underline; }}
  .crumbs .sep {{ color: #555; }}
  .toolbar {{ display: flex; gap: 8px; align-items: center; flex-wrap: wrap;
             margin-bottom: 10px; }}
  .toolbar input[type=search] {{ background: #000; color: #e8eaed;
                                border: 1px solid #3a3f47; border-radius: 8px;
                                padding: 6px 10px; font-size: 13px; width: 220px; }}
  #detail table {{ border-collapse: collapse; width: 100%; font-size: 13px; }}
  #detail th, #detail td {{ text-align: left; padding: 7px 8px;
                           border-bottom: 1px solid #1a1a1a; }}
  #detail th {{ color: #9aa0a6; font-weight: 600; }}
  #detail tr:hover td {{ background: #0a0a0a; }}
  .icon {{ font-size: 15px; }}
  .tree {{ border-left: 2px solid #2a2a2a; margin: 2px 0 10px 14px; padding: 6px 0 6px 8px; }}
  .tnode {{ display: flex; align-items: center; gap: 8px; padding: 4px 6px; font-size: 13px; }}
  .tnode:hover {{ background: #0a0a0a; }}
  .chev {{ background: none; border: none; color: #9aa0a6; cursor: pointer;
          font-size: 12px; width: 18px; padding: 0; flex-shrink: 0; }}
  .chev-spacer {{ width: 18px; flex-shrink: 0; }}
  .tname {{ font-weight: 600; }}
  .tmeta {{ color: #9aa0a6; font-size: 12px; margin-left: auto; padding-right: 6px; }}
  .tchildren {{ margin-left: 4px; }}
  .cdesc {{ color: #9aa0a6; font-size: 12px; margin-top: 1px; overflow-wrap: anywhere; }}
  .treefoot {{ padding: 8px 6px 2px; }}
  .explain {{ border: 1px solid #2a2a2a; border-radius: 10px; padding: 10px 14px;
              margin-bottom: 12px; background: #000; }}
  .explain summary {{ cursor: pointer; color: #d4d4d4; font-weight: 600; }}
  .explain-body {{ color: #c9cdd3; font-size: 14px; line-height: 1.6; margin-top: 8px; }}
  .explain-body p {{ margin: 8px 0; }}
  #statusbar {{ display: flex; align-items: center; gap: 8px; margin-left: auto;
               background: #000; border: 1px solid #2a2a2a; border-radius: 10px;
               padding: 6px 10px; font-size: 12px; min-width: 0; }}
  #sb-text {{ color: #d4d4d4; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 420px; }}
  #sb-bar-wrap {{ width: 140px; height: 8px; background: #1a1a1a; border-radius: 4px; overflow: hidden; flex-shrink: 0; }}
  #sb-bar {{ height: 100%; width: 0%; background: #7c4dff; transition: width .3s; }}
  #sb-error {{ color: #ff6b6b; font-weight: 600; white-space: nowrap; }}
  #sudo-modal {{ position: fixed; inset: 0; background: rgba(0,0,0,.75); display: flex;
                align-items: center; justify-content: center; z-index: 50; }}
  #sudo-modal[hidden] {{ display: none; }}
  .modal-box {{ background: #000; border: 1px solid #444; border-radius: 12px;
                padding: 20px; width: 360px; max-width: 90vw; }}
  .modal-box input {{ width: 100%; box-sizing: border-box; margin: 10px 0; padding: 8px;
                      background: #111; color: #fff; border: 1px solid #444; border-radius: 8px; }}
  .modal-actions {{ display: flex; gap: 8px; justify-content: flex-end; }}
  #jobsec pre {{ background: #000; border: 1px solid #2a2a2a;
                border-radius: 10px; padding: 14px; font-size: 12px;
                line-height: 1.5; max-height: 420px; overflow-y: auto;
                white-space: pre-wrap; word-break: break-all; }}
  #jobprogress-wrap {{ height: 12px; background: #111; border: 1px solid #2a2a2a;
                border-radius: 6px; overflow: hidden; margin: 8px 0 6px; }}
  #jobprogress {{ height: 100%; width: 0%; background: #8ab4f8; transition: width .3s; }}
  #jobstatus {{ color: #9aa0a6; font-size: 13px; margin-bottom: 8px; overflow-wrap: anywhere; }}
  #jobstate.ok {{ color: #6fd08c; }}
  #jobstate.bad {{ color: #f28b82; }}
  .empty {{ color: #9aa0a6; padding: 8px 0; }}
  footer {{ color: #9aa0a6; font-size: 12px; margin-top: 28px;
           border-top: 1px solid #1a1a1a; padding-top: 12px; }}
</style>
</head>
<body>
<header>
  <div class="brand"><span class="logo">🛡️</span><h1>Backup Suite</h1></div>
  <div class="sub">Alle Sicherungen dieses PCs — prüfen &amp; wiederherstellen, ohne Hermes · {now}</div>
  <div class="chips">{chips}</div>
</header>

<div class="actions">
  <button class="btn primary" onclick="startJob('/api/check', {{}})">🔍 Prüfen</button>
  <button class="btn danger" onclick="startJob('/api/restore-all', {{dry_run: dryRun()}})">↺ Alles wiederherstellen</button>
  <label><input type="checkbox" id="dryrun"> Trockenlauf (nur anzeigen)</label>
  <div id="statusbar"><span id="sb-icon">🟢</span><span id="sb-text">Bereit</span><div id="sb-bar-wrap"><div id="sb-bar"></div></div><span id="sb-error"></span></div>
</div>

<div id="sudo-modal" hidden>
  <div class="modal-box">
    <h3>🔐 Root-Passwort</h3>
    <p id="sudo-desc">Dieses Paket braucht Root-Rechte.</p>
    <input type="password" id="sudo-input" placeholder="Passwort" autocomplete="off">
    <div class="modal-actions">
      <button class="btn" onclick="closeSudoModal()">Abbrechen</button>
      <button class="btn primary" onclick="confirmSudo()">Installieren</button>
    </div>
    <p class="cdesc">Wird nur für diese eine Installation verwendet und nicht gespeichert.</p>
  </div>
</div>

<div id="detail" hidden></div>

<section id="jobsec" hidden>
  <h2>Job: <span id="jobtarget"></span> — <span id="jobstate">läuft…</span></h2>
  <div id="jobprogress-wrap">
    <div id="jobprogress"></div>
  </div>
  <div id="jobstatus">Wird gestartet …</div>
  <pre id="console"></pre>
</section>

{sections}

<footer>
  Läuft nur lokal auf 127.0.0.1:{port} · Quellcode: ~/Werkbank/hermes-backup-suite/scripts/backup-suite.py ·
  Backups: {backup_dir}
</footer>

<script>
let timer = null;
const $ = (id) => document.getElementById(id);
function dryRun() {{ return $("dryrun").checked; }}

async function statusPoll() {{
  let j;
  try {{ j = await (await fetch("/api/job")).json(); }} catch (e) {{ return; }}
  const lines = j.lines || [];
  let pct = null;
  for (let i = lines.length - 1; i >= 0; i--) {{
    const m = lines[i].match(/(\d+)%\s+([\d.]+\s*[KMGT]?B\/s)/);
    if (m) {{ pct = parseInt(m[1], 10); break; }}
  }}
  if (pct === null) {{
    const total = lines.find(l => l.startsWith("Gesamt:"));
    if (total) {{
      const n = parseInt(total.match(/Gesamt:\s*(\d+)/)[1], 10);
      const done = lines.filter(l => l.startsWith("inflating:")).length;
      if (n > 0) pct = Math.min(100, Math.round(done / n * 100));
    }}
  }}
  $("sb-bar").style.width = (pct === null ? 0 : pct) + "%";
  if (j.running) {{
    let step = "";
    for (let i = lines.length - 1; i >= 0; i--) {{
      if (lines[i].startsWith("» ") || lines[i].startsWith("  ") || /%/.test(lines[i])) continue;
      if (lines[i] && !lines[i].startsWith("DRY-RUN")) {{ step = lines[i]; break; }}
    }}
    $("sb-icon").textContent = "🟡";
    $("sb-text").textContent = (j.kind || "läuft…") + (step ? " · " + step.replace(/^\[[^\]]+\]\s*/, "") : "");
    $("sb-error").textContent = "";
  }} else if (j.done && j.ok === true) {{
    $("sb-icon").textContent = "🟢";
    $("sb-text").textContent = (j.kind || "Job") + " — fertig ✓ (" + j.done + ")";
    $("sb-error").textContent = "";
  }} else if (j.done && j.ok === false) {{
    $("sb-icon").textContent = "🔴";
    $("sb-text").textContent = (j.kind || "Job") + " — Fehler";
    $("sb-error").textContent = "Fehler! Details im Job-Panel unten";
  }} else {{
    $("sb-icon").textContent = "🟢";
    $("sb-text").textContent = "Bereit";
    $("sb-error").textContent = "";
  }}
}}
setInterval(statusPoll, 2000);
statusPoll();

let pendingInstall = null;
function installProgram(key, root, update) {{
  if (root && !dryRun()) {{
    pendingInstall = {{ kind: 'program', key, update: !!update }};
    $("sudo-desc").textContent = '„' + key + '" braucht Root-Rechte. Bitte Passwort eingeben:';
    $("sudo-input").value = "";
    $("sudo-modal").hidden = false;
    setTimeout(() => $("sudo-input").focus(), 50);
    return;
  }}
  startJob('/api/install-program', {{ program: key, dry_run: dryRun(), update: !!update }});
}}
function installPackage(kind, name) {{
  if (kind === 'dnf' && !dryRun()) {{
    pendingInstall = {{ kind, name }};
    $("sudo-desc").textContent = '„' + name + '" braucht Root-Rechte. Bitte Passwort eingeben:';
    $("sudo-input").value = "";
    $("sudo-modal").hidden = false;
    setTimeout(() => $("sudo-input").focus(), 50);
    return;
  }}
  startJob('/api/install-package', {{ kind, name, dry_run: dryRun() }});
}}
function closeSudoModal() {{ $("sudo-modal").hidden = true; pendingInstall = null; }}
function confirmSudo() {{
  if (!pendingInstall) return;
  const pw = $("sudo-input").value;
  const p = pendingInstall;
  $("sudo-modal").hidden = true;
  pendingInstall = null;
  if (!pw) {{ alert("Kein Passwort eingegeben."); return; }}
  if (p.kind === 'program') {{
    startJob('/api/install-program', {{ program: p.key, dry_run: false, sudo_password: pw, update: !!p.update }});
  }} else {{
    startJob('/api/install-package', {{ kind: p.kind, name: p.name, dry_run: false, sudo_password: pw }});
  }}
}}

async function startJob(url, payload) {{
  $("jobsec").hidden = false;
  $("jobstate").textContent = "läuft…";
  $("jobstate").className = "";
  $("console").textContent = "";
  let r, j;
  try {{
    r = await fetch(url, {{ method: "POST",
      headers: {{ "Content-Type": "application/json" }},
      body: JSON.stringify(payload || {{}}) }});
    j = await r.json();
  }} catch (e) {{
    appendLine("Netzwerkfehler: " + e);
    finish(false);
    return;
  }}
  if (!r.ok) {{
    appendLine("ABGELEHNT: " + (j.error || r.status));
    finish(false);
    return;
  }}
  $("jobtarget").textContent = j.target || "";
  timer = setInterval(poll, 1000);
  poll();
}}

async function poll() {{
  let j;
  try {{ j = await (await fetch("/api/job")).json(); }}
  catch (e) {{ return; }}
  const lines = j.lines || [];
  $("console").textContent = lines.join("\\n");
  $("console").scrollTop = $("console").scrollHeight;
  updateProgress(lines);
  if (j.running) return;
  if (timer) {{ clearInterval(timer); timer = null; }}
  finish(j.ok === true);
}}

function updateProgress(lines) {{
  const bar = $("jobprogress");
  const status = $("jobstatus");
  let pct = null, speed = "", file = "";
  for (let i = lines.length - 1; i >= 0; i--) {{
    const m = lines[i].match(/(\\d+)%\\s+([\\d.]+\\s*[KMGT]?B\\/s)/);
    if (m) {{ pct = parseInt(m[1], 10); speed = m[2]; break; }}
  }}
  const total = lines.find(l => l.startsWith("Gesamt:"));
  if (pct === null && total) {{
    const n = parseInt(total.match(/Gesamt:\\s*(\\d+)/)[1], 10);
    const done = lines.filter(l => l.startsWith("inflating:")).length;
    if (n > 0) pct = Math.min(100, Math.round(done / n * 100));
  }}
  for (let i = lines.length - 1; i >= 0; i--) {{
    if (lines[i].startsWith("» ") || lines[i].startsWith("  ") || /%/.test(lines[i])) continue;
    if (lines[i] && !lines[i].startsWith("DRY-RUN")) {{ file = lines[i]; break; }}
  }}
  if (pct !== null) {{
    bar.style.width = pct + "%";
    status.textContent = pct + "%" + (speed ? " · " + speed : "") +
      (file ? " · " + file : "") + " — Daten werden kopiert …";
  }} else {{
    bar.style.width = "0%";
    const found = [...lines].reverse().find(l => l.startsWith("Backup gefunden:"));
    status.textContent = found ? found : (file || "Wird gestartet …");
  }}
}}

function appendLine(s) {{
  const c = $("console");
  c.textContent += s + "\\n";
  c.scrollTop = c.scrollHeight;
}}

function finish(ok) {{
  $("jobstate").textContent = ok ? "✔ abgeschlossen" : "✘ fehlgeschlagen / abgebrochen";
  $("jobstate").className = ok ? "ok" : "bad";
}}

function fileIcon(name) {{
  if (name.endsWith('.db') || name.endsWith('.sqlite') || name.endsWith('-wal') || name.endsWith('-shm')) return '🗄️';
  if (name.endsWith('.json')) return '🧾';
  if (name.endsWith('.yaml') || name.endsWith('.yml') || name.endsWith('.toml')) return '⚙️';
  if (name.endsWith('.sh') || name.endsWith('.py')) return '📜';
  if (name.endsWith('.zip') || name.endsWith('.7z') || name.endsWith('.rar')) return '🗜️';
  return '📄';
}}
function humanBytes(n) {{
  if (n < 1024) return n + ' B';
  if (n < 1048576) return (n / 1024).toFixed(1) + ' KB';
  if (n < 1073741824) return (n / 1048576).toFixed(1) + ' MB';
  return (n / 1073741824).toFixed(2) + ' GB';
}}

let sel = new Set();
let view = {{ kind: null, file: null, key: null, prefix: '' }};
const ZIP_CATEGORIES = {zip_categories};

async function browse(kind, file, prefix) {{
  view = {{ kind, file: file || null, key: null, prefix: prefix || '' }};
  const q = 'kind=zip&file=' + encodeURIComponent(file) +
            (prefix ? '&prefix=' + encodeURIComponent(prefix) : '');
  await loadView(q);
}}
async function browseSync(key, prefix) {{
  view = {{ kind: 'sync', file: null, key, prefix: prefix || '' }};
  const q = 'kind=sync&target=' + encodeURIComponent(key) +
            (prefix ? '&prefix=' + encodeURIComponent(prefix) : '');
  await loadView(q);
}}
async function loadView(q) {{
  const d = $("detail");
  d.hidden = false;
  d.innerHTML = "<h3>Lade…</h3>";
  let j;
  try {{ j = await (await fetch('/api/detail?' + q)).json(); }}
  catch (e) {{ d.innerHTML = "<h3>Fehler</h3><pre>" + e + "</pre>"; return; }}
  if (j.error) {{ d.innerHTML = "<h3>Fehler</h3><pre>" + j.error + "</pre>"; return; }}
  renderView(j);
}}

function crumbsHtml(rootLabel, prefix) {{
  let h = "<div class='crumbs'>";
  const parts = prefix.split('/').filter(Boolean);
  h += "<button onclick='goRoot()'>" + rootLabel + "</button>";
  let acc = '';
  parts.forEach((p, i) => {{
    acc += p + '/';
    h += "<span class='sep'>›</span><button onclick='goPrefix(\\"" + acc + "\\")'>" + p + "</button>";
  }});
  h += "</div>";
  return h;
}}
function goRoot() {{
  if (view.kind === 'zip') browse('zip', view.file, '');
  else browseSync(view.key, '');
}}
function goPrefix(p) {{
  if (view.kind === 'zip') browse('zip', view.file, p);
  else browseSync(view.key, p);
}}
function goBack() {{
  const parts = view.prefix.split('/').filter(Boolean);
  if (parts.length) {{
    parts.pop();
    goPrefix(parts.length ? parts.join('/') + '/' : '');
  }} else {{
    closeDetail();
  }}
}}
function closeDetail() {{
  $("detail").hidden = true;
  window.scrollTo({{ top: 0, behavior: 'smooth' }});
}}

function renderView(j) {{
  const d = $("detail");
  let html = '';
  if (j.kind === 'zip') {{
    html += crumbsHtml('📦 ' + j.name, j.prefix);
    html += "<div class='toolbar'>";
    html += "<button class='btn small' onclick='goBack()' title='Eine Ebene zurück / zur Übersicht'>← Zurück</button>";
    html += "<input type='search' placeholder='🔍 Filter…' oninput='filterRows(this.value)'>";
    html += "<span style='color:#9aa0a6;font-size:12px'>" + j.count + " Dateien gesamt · " +
            (j.integrity ? "✓ Integrität OK" : "✘ INTEGRITÄT FEHLER") + "</span>";
    html += "</div>";
    html += "<table><tr><th></th><th>Name</th><th>Inhalt</th><th>Größe</th><th></th></tr>";
    for (const g of (j.dirs || [])) {{
      const path = j.prefix + g.name + '/';
      html += "<tr data-name='" + g.name.toLowerCase() + "'><td><input type='checkbox' value='" + path + "' " +
              (sel.has(path) ? 'checked' : '') + " onchange='toggleSel(this)'></td>" +
              "<td><span class='icon'>📁</span> <a href='#' onclick='event.preventDefault();browse(\\'zip\\', \\'" + j.name + "\\', \\'" + path + "\\')' style='color:#8ab4f8'>" + g.name + "</a></td>" +
              "<td>" + g.count + " Dateien</td><td>" + humanBytes(g.bytes) + "</td>" +
              "<td><button class='btn small' onclick=\\"restoreZipPath('" + j.name + "', '" + path + "')\\">↺ Ordner</button></td></tr>";
    }}
    for (const f of (j.files || [])) {{
      html += "<tr data-name='" + f.name.toLowerCase() + "'><td><input type='checkbox' value='" + f.path + "' " +
              (sel.has(f.path) ? 'checked' : '') + " onchange='toggleSel(this)'></td>" +
              "<td><span class='icon'>" + fileIcon(f.name) + "</span> " + f.name + "</td>" +
              "<td>—</td><td>" + humanBytes(f.bytes) + "</td>" +
              "<td><button class='btn small' onclick=\\"restoreZipPath('" + j.name + "', '" + f.path + "')\\">↺ Datei</button></td></tr>";
    }}
    html += "</table>";
    html += "<p><button class='btn danger' onclick='restoreZipSelection()'>Ausgewählte wiederherstellen (" + sel.size + ")</button></p>";
  }} else {{
    html += crumbsHtml('☁️ ' + j.name, j.prefix);
    html += "<div class='toolbar'>";
    html += "<button class='btn small' onclick='goBack()' title='Eine Ebene zurück / zur Übersicht'>← Zurück</button>";
    html += "<input type='search' placeholder='🔍 Filter…' oninput='filterRows(this.value)'>";
    html += "<span style='color:#9aa0a6;font-size:12px'>" + j.size + " · " + (j.count ?? '—') + " Dateien · neueste: " + j.newest + "</span>";
    html += "</div>";
    html += "<table><tr><th></th><th>Name</th><th>Typ</th><th></th></tr>";
    for (const e of (j.first_level || [])) {{
      const val = j.prefix ? j.prefix + '/' + e.name : e.name;
      html += "<tr data-name='" + e.name.toLowerCase() + "'><td><input type='checkbox' value='" + val + "' " +
              (sel.has(val) ? 'checked' : '') + " onchange='toggleSel(this)'></td>" +
              "<td><span class='icon'>" + (e.kind === 'dir' ? '📁' : fileIcon(e.name)) + "</span> " +
              (e.kind === 'dir'
                ? "<a href='#' onclick='event.preventDefault();browseSync(\\'" + j.key + "\\', \\'" + val + "\\')' style='color:#8ab4f8'>" + e.name + "</a>"
                : e.name) + "</td>" +
              "<td>" + (e.kind === 'dir' ? 'Ordner' : 'Datei') + "</td>" +
              "<td><button class='btn small' onclick=\\"restoreSyncPath('" + j.key + "', '" + val + "')\\">↺ Wiederherstellen</button></td></tr>";
    }}
    html += "</table>";
    html += "<p><button class='btn danger' onclick='restoreSyncSelection()'>Ausgewählte wiederherstellen (" + sel.size + ")</button></p>";
  }}
  d.innerHTML = html;
}}

function toggleSel(cb) {{
  if (cb.checked) sel.add(cb.value); else sel.delete(cb.value);
}}
function filterRows(q) {{
  q = q.toLowerCase();
  document.querySelectorAll('#detail tbody tr, #detail table tr[data-name]').forEach(tr => {{
    tr.style.display = (!q || (tr.dataset.name || '').includes(q)) ? '' : 'none';
  }});
}}
async function restoreZipPath(file, path) {{
  await startJob('/api/restore-zip-files', {{ file, paths: [path], dry_run: dryRun() }});
}}
async function restoreZipSelection() {{
  if (!sel.size) {{ alert('Nichts ausgewählt.'); return; }}
  await startJob('/api/restore-zip-files', {{ file: view.file, paths: [...sel], dry_run: dryRun() }});
}}
async function restoreSyncPath(key, subdir) {{
  await startJob('/api/restore-sync-subdirs', {{ target: key, subdirs: [subdir], dry_run: dryRun() }});
}}
async function restoreSyncSelection() {{
  if (!sel.size) {{ alert('Nichts ausgewählt.'); return; }}
  await startJob('/api/restore-sync-subdirs', {{ target: view.key, subdirs: [...sel], dry_run: dryRun() }});
}}

// ---------- Inline-Baum (Veeam-artig, direkt unter der Backup-Zeile) ----------

const treeCache = new Map();
const MONTHS_DE = ['Januar', 'Februar', 'März', 'April', 'Mai', 'Juni', 'Juli',
                   'August', 'September', 'Oktober', 'November', 'Dezember'];

function treeId(kind, key) {{
  return 'tree-' + kind + '-' + key.replace(/[^a-zA-Z0-9]/g, '_');
}}

async function toggleTree(kind, key, zipKind, date) {{
  const el = document.getElementById(treeId(kind, key));
  if (!el) return;
  if (!el.hidden) {{ el.hidden = true; return; }}
  el.hidden = false;
  if (el.dataset.loaded) return;
  el.dataset.loaded = '1';
  el.innerHTML = '<div class="empty">Lade…</div>';
  try {{
    if (kind === 'zip') {{
      const root = await loadChildren('zip', key, '');
      el.innerHTML = renderZipCategories(key, zipKind || 'hermes', date || '', root);
    }} else {{
      const nodes = await loadChildren(kind, key, '');
      el.innerHTML = renderTreeNodes(kind, key, nodes, 0, '') +
        '<div class="treefoot"><button class="btn danger" onclick="restoreTreeSelection(\\'' + kind + '\\', \\'' + key + '\\')">Ausgewählte wiederherstellen (' + sel.size + ')</button></div>';
    }}
  }} catch (e) {{
    el.innerHTML = '<div class="empty">Fehler: ' + e + '</div>';
  }}
}}

function renderZipCategories(file, zipKind, date, root) {{
  const cats = ZIP_CATEGORIES[zipKind] || [];
  const byPath = new Map();
  for (const n of root) byPath.set(n.path, n);
  let html = '';
  for (const c of cats) {{
    const present = c.paths.filter(p => byPath.has(p));
    if (!present.length) continue;
    const bytes = present.reduce((s, p) => s + (byPath.get(p).bytes || 0), 0);
    const arr = '[' + present.map(p => "'" + p + "'").join(',') + ']';
    html += '<div class="tnode" style="padding-left:0">' +
      '<button class="chev" onclick="expandCategory(this, \\'' + file + '\\', ' + arr + ', \\'' + (c.expand || '') + '\\', \\'' + (c.catalog || '') + '\\')">▸</button>' +
      '<span class="icon">' + c.icon + '</span>' +
      '<span class="tname">' + c.title + '</span>' +
      '<span class="tmeta">' + c.desc + ' · ' + date + ' · ' + humanBytes(bytes) + '</span>' +
      '<button class="btn small" onclick="restoreTreePaths(\\'zip\\', \\'' + file + '\\', ' + arr + ')">↺ Wiederherstellen</button>' +
      '</div><div class="tchildren" hidden></div>';
  }}
  return html || '<div class="empty">Keine Kategorien für diese Version.</div>';
}}

async function expandCategory(btn, file, paths, expandPrefix, catalog) {{
  const box = btn.parentElement.nextElementSibling;
  if (!box || !box.classList.contains('tchildren')) return;
  if (!box.hidden) {{ box.hidden = true; btn.textContent = '▸'; return; }}
  if (!box.dataset.loaded) {{
    box.dataset.loaded = '1';
    box.innerHTML = '<div class="empty">Lade…</div>';
    try {{
      if (catalog) {{
        const j = await (await fetch('/api/catalog?file=' + encodeURIComponent(file) + '&view=' + encodeURIComponent(catalog))).json();
        if (j.error) throw new Error(j.error);
        box.innerHTML = renderCatalog(catalog, j, file);
      }} else if (expandPrefix) {{
        const children = await loadChildren('zip', file, expandPrefix);
        box.innerHTML = renderTreeNodes('zip', file, children, 1, expandPrefix);
      }} else {{
        const root = await loadChildren('zip', file, '');
        const wanted = new Set(paths);
        box.innerHTML = root.filter(n => wanted.has(n.path))
          .map(n => treeNodeHtml('zip', file, n, 1)).join('');
      }}
    }} catch (e) {{
      box.innerHTML = '<div class="empty">Fehler: ' + e + '</div>';
    }}
  }}
  box.hidden = false;
  btn.textContent = '▾';
}}

const FRIENDLY_TENCENTDB = {{ 'memory-tdai': 'TencentDB', 'instances': 'Erinnerungen',
  'conversations': 'Gesprächsverlauf', 'records': 'Aufzeichnungen', 'profiles': 'Profile' }};
function friendlyName(n) {{
  if (n.path.startsWith('tencentdb/') && FRIENDLY_TENCENTDB[n.name]) return FRIENDLY_TENCENTDB[n.name];
  return n.name;
}}

function fmtDate(ts) {{
  const d = new Date(ts * 1000);
  return String(d.getDate()).padStart(2, '0') + '.' + String(d.getMonth() + 1).padStart(2, '0') + '.' + d.getFullYear();
}}

function catalogRow(icon, name, desc, restoreFn, depth, check) {{
  const cb = check
    ? '<input type="checkbox" ' + (check.value && sel.has(check.value) ? 'checked' : '') +
      ' onchange="' + check.onchange + '">'
    : '<span class="chev-spacer"></span>';
  return '<div class="tnode" style="padding-left:' + (depth * 20) + 'px; align-items:flex-start">' +
    cb + '<span class="icon">' + icon + '</span>' +
    '<div style="flex:1; min-width:0"><div class="tname">' + name + '</div>' +
    (desc ? '<div class="cdesc">' + desc + '</div>' : '') + '</div>' +
    (restoreFn ? '<button class="btn small" onclick="' + restoreFn + '">↺ Wiederherstellen</button>' : '') +
    '</div>';
}}

function groupHeader(icon, name, count, depth, childrenHtml, groupCheck, desc, restoreFn) {{
  const cb = groupCheck
    ? '<input type="checkbox" onchange="' + groupCheck + '">'
    : '';
  return '<div class="tnode" style="padding-left:' + (depth * 20) + 'px">' +
    '<button class="chev" onclick="toggleChildren(this)">▸</button>' + cb +
    '<span class="icon">' + icon + '</span><span class="tname">' + name + '</span>' +
    '<span class="tmeta">' + count + '</span>' +
    (restoreFn ? '<button class="btn small" onclick="' + restoreFn + '">↺ Wiederherstellen</button>' : '') +
    '</div>' +
    (desc ? '<div class="cdesc" style="padding-left:' + (depth * 20 + 24) + 'px">' + desc + '</div>' : '') +
    '<div class="tchildren" hidden>' + childrenHtml + '</div>';
}}

function toggleChildren(btn) {{
  const box = btn.parentElement.nextElementSibling;
  if (!box || !box.classList.contains('tchildren')) return;
  box.hidden = !box.hidden;
  btn.textContent = box.hidden ? '▸' : '▾';
}}

function toggleGroupSel(cb, values) {{
  for (const v of values) {{ if (cb.checked) sel.add(v); else sel.delete(v); }}
  const box = cb.parentElement.nextElementSibling;
  if (box) {{
    box.querySelectorAll('input[type=checkbox]').forEach(i => {{ i.checked = cb.checked; }});
  }}
}}

function toggleFilesSel(cb, files) {{
  for (const f of files) {{ if (cb.checked) sel.add(f); else sel.delete(f); }}
}}

function catalogFooter(file) {{
  return '<div class="treefoot"><button class="btn danger" onclick="restoreTreePaths(\\'zip\\', \\'' + file + '\\', [...sel])">Ausgewählte wiederherstellen</button></div>';
}}

function renderCatalog(view, j, file) {{
  if (view === 'sessions') {{
    return j.groups.map(g => groupHeader('📁', g.name, g.sessions.length + ' Sessions', 1,
      g.sessions.map(s => {{
        const eff = s.files.length ? s.files : ['state.db'];
        const arr = '[' + eff.map(p => "'" + p + "'").join(',') + ']';
        const fn = 'restoreTreePaths(\\'zip\\', \\'' + file + '\\', ' + arr + ')';
        const check = {{ value: eff[0], onchange: 'toggleFilesSel(this, ' + arr + ')' }};
        return catalogRow('💬', s.title,
          fmtDate(s.started) + ' · ' + s.messages + ' Nachrichten' +
          (s.files.length ? '' : ' · liegt in der Gesamtdatenbank — wird mit ihr wiederhergestellt'),
          fn, 2, check);
      }}).join(''),
      'toggleGroupSel(this, ' + JSON.stringify(g.sessions.flatMap(s => s.files.length ? s.files : ['state.db'])) + ')')).join('') +
      catalogFooter(file);
  }}
  if (view === 'skills') {{
    return j.categories.map(c => groupHeader('📂', c.name, c.skills.length + ' Skills', 1,
      c.skills.map(s => catalogRow('🧩', s.name, s.desc,
        'restoreTreePath(\\'zip\\', \\'' + file + '\\', \\'' + s.path + '\\')', 2,
        {{ value: s.path, onchange: 'toggleSel(this)' }})).join(''),
      'toggleGroupSel(this, ' + JSON.stringify(c.skills.map(s => s.path)) + ')', c.desc)).join('') +
      catalogFooter(file);
  }}
  if (view === 'plugins') {{
    return j.plugins.map(p => catalogRow('🔌', p.name, p.desc,
      'restoreTreePath(\\'zip\\', \\'' + file + '\\', \\'' + p.path + '\\')', 1,
      {{ value: p.path, onchange: 'toggleSel(this)' }})).join('') + catalogFooter(file);
  }}
  if (view === 'cron') {{
    return j.jobs.map(jj => catalogRow(jj.enabled ? '⏰' : '⏸️', jj.name,
      (jj.when ? jj.when + ' · ' : '') + jj.desc,
      'restoreTreePath(\\'zip\\', \\'' + file + '\\', \\'cron/\\')', 1,
      {{ value: 'cron/', onchange: 'toggleSel(this)' }})).join('') + catalogFooter(file);
  }}
  if (view === 'systemdaten') {{
    return j.items.map(it => catalogRow('⚙️', it.name, it.desc,
      'restoreTreePath(\\'zip\\', \\'' + file + '\\', \\'' + it.path + '\\')', 1,
      {{ value: it.path, onchange: 'toggleSel(this)' }})).join('') + catalogFooter(file);
  }}
  if (view === 'tencentdb') {{
    const row = it => catalogRow('🧠', it.name, it.desc,
      'restoreTreePath(\\'zip\\', \\'' + it.file + '\\', \\'' + it.path + '\\')', 3,
      {{ value: it.path, onchange: 'toggleSel(this)' }});
    const gwArr = '[' + j.gateway.map(g => "'" + g.path + "'").join(',') + ']';
    const tdbChildren =
      groupHeader('🗄️', 'DB-Daten', j.data.length + ' Bereiche', 2,
        j.data.map(row).join(''), null, null,
        'restoreTreePath(\\'zip\\', \\'' + file + '\\', \\'tencentdb/\\')') +
      groupHeader('🔧', 'Gateway', j.gateway.length + ' Teile', 2,
        j.gateway.map(row).join(''), null, null,
        'restoreTreePaths(\\'zip\\', \\'' + (j.gateway[0] ? j.gateway[0].file : file) + '\\', ' + gwArr + ')');
    return groupHeader('🧠', 'TencentDB', 'Alles in einem Schritt', 1, tdbChildren, null,
        'Daten + Gateway + Code-Patches in einem Schritt',
        'startJob(\\'/api/restore-tencentdb\\', {{file: \\'' + file + '\\', dry_run: dryRun()}})') +
      (j.hermes && j.hermes.length
        ? groupHeader('📝', 'Interne Hermes-Erinnerung', j.hermes.length + ' Einträge', 1,
            j.hermes.map(it => catalogRow('📝', it.name, it.desc,
              'restoreTreePath(\\'zip\\', \\'' + it.file + '\\', \\'' + it.path + '\\')', 2,
              {{ value: it.path, onchange: 'toggleSel(this)' }})).join(''), null, null,
            'restoreTreePath(\\'zip\\', \\'' + file + '\\', \\'memories/\\')')
        : '');
  }}
  if (view === 'listen') {{
    return groupHeader('📦', 'Flatpak-Programme', j.flatpaks.length + ' Apps', 1,
        j.flatpaks.map(p => catalogRow('📦', p.name, p.id + (p.version ? ' · ' + p.version : ''),
          'installPackage(\\'flatpak\\', \\'' + p.id + '\\')', 2)).join(''),
        null) +
      groupHeader('🖥️', 'System-Pakete (dnf)', j.dnf.length + ' Pakete', 1,
        j.dnf.map(p => catalogRow('📦', p.name, '',
          'installPackage(\\'dnf\\', \\'' + p.name + '\\')', 2)).join(''),
        null);
  }}
  if (['desktop', 'dienste', 'hermes', 'zugang', 'browser', 'obsidian'].includes(view)) {{
    return j.items.map(it => catalogRow('📄', it.name, it.desc,
      'restoreTreePath(\\'zip\\', \\'' + file + '\\', \\'' + it.path + '\\')', 1,
      {{ value: it.path, onchange: 'toggleSel(this)' }})).join('') + catalogFooter(file);
  }}
  return '<div class="empty">Unbekannte Ansicht.</div>';
}}

async function loadChildren(kind, key, prefix) {{
  const cacheKey = kind + '|' + key + '|' + prefix;
  if (treeCache.has(cacheKey)) return treeCache.get(cacheKey);
  const q = kind === 'zip'
    ? 'kind=zip&file=' + encodeURIComponent(key) + (prefix ? '&prefix=' + encodeURIComponent(prefix) : '')
    : 'kind=sync&target=' + encodeURIComponent(key) + (prefix ? '&prefix=' + encodeURIComponent(prefix) : '');
  const j = await (await fetch('/api/detail?' + q)).json();
  if (j.error) throw new Error(j.error);
  const nodes = [];
  if (kind === 'zip') {{
    for (const d of (j.dirs || []))
      nodes.push({{ name: d.name, kind: 'dir', count: d.count, bytes: d.bytes, path: prefix + d.name + '/' }});
    for (const f of (j.files || []))
      nodes.push({{ name: f.name, kind: 'file', bytes: f.bytes, path: f.path }});
    nodes.sort((a, b) => (a.kind === b.kind ? a.name.localeCompare(b.name) : (a.kind === 'dir' ? -1 : 1)));
  }} else {{
    for (const e of (j.first_level || []))
      nodes.push({{ name: e.name, kind: e.kind, path: prefix ? prefix + '/' + e.name : e.name }});
  }}
  treeCache.set(cacheKey, nodes);
  return nodes;
}}

function monthOf(name) {{
  const m = name.match(/_(\d{{4}})(\d{{2}})\d{{2}}_/) || name.match(/_(\d{{4}})(\d{{2}})\d{{2}}\b/);
  if (!m) return null;
  return {{ key: m[1] + '-' + m[2], label: MONTHS_DE[parseInt(m[2], 10) - 1] + ' ' + m[1] }};
}}

function componentIcon(name) {{
  const map = {{ tencentdb: '🗄️', sessions: '🕐', skills: '🧠', plugins: '🔌', cron: '⏰',
                cache: '🗂️', logs: '📝', '.curator_backups': '💾', 'memory-tdai': '🗄️',
                instances: '🗄️', conversations: '💬', records: '📋', profiles: '👤' }};
  return map[name] || '📁';
}}

function renderTreeNodes(kind, key, nodes, depth, prefix) {{
  let html = '';
  let items = nodes;
  if (kind === 'zip' && prefix === 'sessions') {{
    const months = new Map();
    const rest = [];
    for (const n of nodes) {{
      if (n.kind === 'file') {{
        const mo = monthOf(n.name);
        if (mo) {{
          if (!months.has(mo.key)) months.set(mo.key, {{ label: mo.label, files: [] }});
          months.get(mo.key).files.push(n);
        }} else rest.push(n);
      }} else rest.push(n);
    }}
    const monthNodes = [...months.entries()].sort((a, b) => b[0].localeCompare(a[0]))
      .map(([k, v]) => ({{ name: v.label, kind: 'month', files: v.files }}));
    html += monthNodes.map(m => monthNodeHtml(kind, key, m, depth)).join('');
    items = rest;
  }}
  for (const n of items) html += treeNodeHtml(kind, key, n, depth);
  return html;
}}

function monthNodeHtml(kind, key, m, depth) {{
  const paths = m.files.map(f => f.path);
  const arr = '[' + paths.map(p => "'" + p + "'").join(',') + ']';
  const allChecked = paths.length && paths.every(p => sel.has(p));
  return '<div class="tnode" style="padding-left:' + (depth * 20) + 'px">' +
    '<button class="chev" onclick="expandMonth(this, \\'' + key + '\\', ' + arr + ')">▸</button>' +
    '<input type="checkbox" ' + (allChecked ? 'checked' : '') + ' onchange="toggleMonth(this, ' + arr + ')">' +
    '<span class="icon">📅</span><span class="tname">' + m.name + '</span>' +
    '<span class="tmeta">' + m.files.length + ' Sessions</span>' +
    '<button class="btn small" onclick="restoreTreePaths(\\'' + kind + '\\', \\'' + key + '\\', ' + arr + ')">↺ Monat</button>' +
    '</div><div class="tchildren" hidden></div>';
}}

function treeNodeHtml(kind, key, n, depth) {{
  const icon = n.kind === 'dir' ? componentIcon(n.name) : fileIcon(n.name);
  const meta = n.kind === 'dir'
    ? (n.count != null ? n.count + ' Dateien' : 'Ordner')
    : humanBytes(n.bytes || 0);
  return '<div class="tnode" style="padding-left:' + (depth * 20) + 'px">' +
    (n.kind === 'dir'
      ? '<button class="chev" onclick="expandNode(this, \\'' + kind + '\\', \\'' + key + '\\', \\'' + n.path + '\\')">▸</button>'
      : '<span class="chev-spacer"></span>') +
    '<input type="checkbox" value="' + n.path + '" ' + (sel.has(n.path) ? 'checked' : '') + ' onchange="toggleSel(this)">' +
    '<span class="icon">' + icon + '</span>' +
    '<span class="tname">' + friendlyName(n) + '</span>' +
    '<span class="tmeta">' + meta + '</span>' +
    '<button class="btn small" onclick="restoreTreePath(\\'' + kind + '\\', \\'' + key + '\\', \\'' + n.path + '\\')">↺ Wiederherstellen</button>' +
    '</div>' + (n.kind === 'dir' ? '<div class="tchildren" hidden></div>' : '');
}}

async function expandNode(btn, kind, key, path) {{
  const box = btn.parentElement.nextElementSibling;
  if (!box || !box.classList.contains('tchildren')) return;
  if (!box.hidden) {{ box.hidden = true; btn.textContent = '▸'; return; }}
  if (!box.dataset.loaded) {{
    box.dataset.loaded = '1';
    box.innerHTML = '<div class="empty">Lade…</div>';
    try {{
      const children = await loadChildren(kind, key, path);
      const depth = parseInt(btn.parentElement.style.paddingLeft, 10) / 20 + 1;
      box.innerHTML = renderTreeNodes(kind, key, children, depth, path);
    }} catch (e) {{
      box.innerHTML = '<div class="empty">Fehler: ' + e + '</div>';
    }}
  }}
  box.hidden = false;
  btn.textContent = '▾';
}}

function expandMonth(btn, key, paths) {{
  const box = btn.parentElement.nextElementSibling;
  if (!box || !box.classList.contains('tchildren')) return;
  if (!box.hidden) {{ box.hidden = true; btn.textContent = '▸'; return; }}
  if (!box.dataset.loaded) {{
    box.dataset.loaded = '1';
    box.innerHTML = paths.map(p => {{
      const name = p.split('/').pop();
      return '<div class="tnode" style="padding-left:20px"><span class="chev-spacer"></span>' +
        '<input type="checkbox" value="' + p + '" ' + (sel.has(p) ? 'checked' : '') + ' onchange="toggleSel(this)">' +
        '<span class="icon">🧾</span><span class="tname">' + name + '</span>' +
        '<button class="btn small" onclick="restoreTreePath(\\'zip\\', \\'' + key + '\\', \\'' + p + '\\')">↺ Wiederherstellen</button></div>';
    }}).join('');
  }}
  box.hidden = false;
  btn.textContent = '▾';
}}

function toggleMonth(cb, paths) {{
  for (const p of paths) {{ if (cb.checked) sel.add(p); else sel.delete(p); }}
}}

async function restoreTreePath(kind, key, path) {{
  await restoreTreePaths(kind, key, [path]);
}}
async function restoreTreePaths(kind, key, paths) {{
  if (!paths || !paths.length) {{ alert('Nichts ausgewählt.'); return; }}
  if (kind === 'zip') await startJob('/api/restore-zip-files', {{ file: key, paths, dry_run: dryRun() }});
  else await startJob('/api/restore-sync-subdirs', {{ target: key, subdirs: paths, dry_run: dryRun() }});
}}
async function restoreTreeSelection(kind, key) {{
  if (!sel.size) {{ alert('Nichts ausgewählt.'); return; }}
  await restoreTreePaths(kind, key, [...sel]);
}}
</script>
</body>
</html>
"""


def zip_text(zip_path, entry, limit=300000):
    try:
        out = subprocess.run(["unzip", "-p", zip_path, entry],
                             capture_output=True, text=True, timeout=30)
        if out.returncode != 0:
            return None
        return out.stdout[:limit]
    except Exception:
        return None


def parse_kv_frontmatter(text):
    """name:/description:-Zeilen aus YAML-Frontmatter oder einfacher YAML-Datei."""
    if not text:
        return {}
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end < 0:
            return {}
        body = text[3:end]
    else:
        body = "\n".join(text.splitlines()[:25])
    fm = {}
    lines = body.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        m = re.match(r"^([\w-]+):\s*(.*?)\s*$", line)
        if m and m.group(1) in ("name", "display_name", "description"):
            key, val = m.group(1), m.group(2)
            if val in (">", ">-", "|", "|-"):
                parts = []
                i += 1
                while i < len(lines) and (lines[i].startswith(" ") or lines[i].startswith("\t")):
                    parts.append(lines[i].strip())
                    i += 1
                fm[key] = " ".join(parts) if val.startswith(">") else "\n".join(parts)
                continue
            fm[key] = val.strip().strip("\"'")
        i += 1
    return fm


def _session_key_from_dump(filename):
    base = filename[len("sessions/request_dump_"):] if filename.startswith("sessions/request_dump_") else filename
    first = base.split("_")[0]
    return first


def catalog_sessions(zip_path):
    """Sessions mit echten Titeln + Projekt-Namen aus state.db / projects.db.
    Projekt-Zuordnung wie in der Desktop-App: project_id, sonst cwd-Prefix
    gegen primary_path der Projekte (längster Treffer gewinnt)."""
    import sqlite3
    tmp = tempfile.mkdtemp(prefix="suite-catalog-")
    try:
        subprocess.run(["unzip", "-o", "-q", zip_path, "-d", tmp,
                        "state.db", "projects.db"],
                       capture_output=True, timeout=60)
        projects = {}
        prefixes = []
        try:
            con = sqlite3.connect(os.path.join(tmp, "projects.db"))
            for pid, name, primary in con.execute(
                    "SELECT id, name, primary_path FROM projects"):
                projects[pid] = name
                if primary:
                    prefixes.append((primary.rstrip("/") + "/", name))
        except Exception:
            pass
        prefixes.sort(key=lambda t: -len(t[0]))
        rows = []
        try:
            con = sqlite3.connect(os.path.join(tmp, "state.db"))
            for sid, title, pid, started, msgs, cwd in con.execute(
                    "SELECT id, title, project_id, started_at, message_count, cwd "
                    "FROM sessions ORDER BY started_at DESC"):
                rows.append({"id": sid, "title": title or "Ohne Titel",
                             "project_id": pid, "started": started,
                             "messages": msgs or 0, "cwd": cwd or ""})
        except Exception as exc:
            return {"error": f"state.db nicht lesbar: {exc}"}
        dumps = {}
        _, entries, _ = zip_listing(zip_path)
        for entry, _size in entries:
            if entry.startswith("sessions/request_dump_") and entry.endswith(".json"):
                dumps.setdefault(_session_key_from_dump(entry), []).append(entry)
        groups = {}
        for r in rows:
            pname = projects.get(r["project_id"]) if r["project_id"] else None
            if not pname and r["cwd"]:
                for prefix, name in prefixes:
                    if r["cwd"] == prefix.rstrip("/") or r["cwd"].startswith(prefix):
                        pname = name
                        break
            key = pname or "Ohne Projekt"
            files = dumps.get(r["id"], [])
            groups.setdefault(key, []).append({
                "title": r["title"], "started": r["started"],
                "messages": r["messages"], "files": files})
        out = []
        for name, items in sorted(groups.items(), key=lambda kv: (kv[0] == "Ohne Projekt", kv[0])):
            out.append({"name": name, "sessions": items})
        return {"groups": out}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


SKILL_CATEGORY_NAMES = {
    "apple": "Apple", "autonomous-ai-agents": "Autonome Agenten",
    "creative": "Kreativ", "data-science": "Datenwissenschaft",
    "devops": "DevOps", "email": "E-Mail", "github": "GitHub",
    "media": "Medien", "mlops": "ML & Modelle",
    "productivity": "Produktivität", "research": "Recherche",
    "software-development": "Softwareentwicklung", "Allgemein": "Allgemein",
}

SKILL_CATEGORY_DESCS = {
    "Allgemein": "Allzweck-Skills ohne festes Themengebiet",
    "Apple": "Apple-Produkte: iMessage, Erinnerungen, Notizen, Find My",
    "Autonome Agenten": "Andere KI-Agenten steuern (Claude Code, Codex, OpenCode)",
    "Kreativ": "Design, Bilder, Musik, Diagramme & kreative Medien",
    "Datenwissenschaft": "Datenanalyse, Statistiken & wissenschaftliche Arbeit",
    "DevOps": "Server, Updates, Pakete & System-Administration",
    "E-Mail": "Posteingang, E-Mail-Programme & Triage",
    "GitHub": "Repos, Issues, Pull Requests & Code-Reviews",
    "Medien": "Audio, Video, GIFs & YouTube-Inhalte",
    "ML & Modelle": "Lokale LLMs, Inferenz-Server & Modell-Benchmarks",
    "Note taking": "Notizen erstellen, suchen & pflegen",
    "Produktivität": "Dokumente, Tabellen, Kalender, Aufgaben & Office",
    "Recherche": "Web-Recherche, Quellen prüfen & Wissensdatenbanken",
    "Smart home": "Home Assistant, Hue, ESPHome & Smart-Home-Geräte",
    "Social media": "X/Twitter, Yuanbao & soziale Netzwerke",
    "Softwareentwicklung": "Code schreiben, testen, debuggen & reviewen",
    "Web": "Webseiten, Browser-Automatisierung & QA",
}


def catalog_skills(zip_path):
    """Skills nach Kategorie-Ordner, mit Name + Beschreibung aus SKILL.md."""
    cats = {}
    _, entries, _ = zip_listing(zip_path)
    for entry, _size in entries:
        if not entry.startswith("skills/") or not entry.endswith("/SKILL.md"):
            continue
        parts = entry.split("/")
        if len(parts) >= 4:
            cat, skill = parts[1], parts[2]
        else:
            cat, skill = "Allgemein", parts[1]
        if cat.startswith("."):
            continue
        fm = parse_kv_frontmatter(zip_text(zip_path, entry, limit=4000) or "")
        cats.setdefault(cat, []).append({
            "name": fm.get("name", skill), "desc": fm.get("description", ""),
            "path": "/".join(parts[:-1]) + "/"})
    return {"categories": [{"name": SKILL_CATEGORY_NAMES.get(k, k.replace("-", " ").capitalize()),
                            "desc": SKILL_CATEGORY_DESCS.get(SKILL_CATEGORY_NAMES.get(k, k.replace("-", " ").capitalize()), ""),
                            "skills": sorted(v, key=lambda s: s["name"])}
                           for k, v in sorted(cats.items())]}


FRIENDLY_PLUGINS = {
    "hermes-mobile-app-connector": "Verbindet die Hermes-Mobile-App mit diesem PC",
    "homeassistant": "Steuert Home Assistant — Geräte, Automationen & Sensoren",
    "qqbot": "Chat-Bot für QQ",
    "weixin": "Chat-Bot für WeChat (微信)",
}


def catalog_plugins(zip_path):
    """Plugins mit Anzeigename + Beschreibung aus plugin.yaml."""
    _, entries, _ = zip_listing(zip_path)
    dirs = sorted({e.split("/")[1] for e, _s in entries
                   if e.startswith("plugins/") and len(e.split("/")) > 2
                   and not e.startswith("plugins/.")})
    out = []
    for d in dirs:
        fm = parse_kv_frontmatter(zip_text(zip_path, f"plugins/{d}/plugin.yaml", limit=4000) or "")
        name = fm.get("display_name") or fm.get("name") or d.replace("-", " ").replace("_", " ").title()
        desc = fm.get("description", "")
        if not desc or len(desc) < 12:
            desc = FRIENDLY_PLUGINS.get(d, desc)
        out.append({"name": name, "desc": desc, "path": f"plugins/{d}/"})
    return {"plugins": out}


def catalog_cron(zip_path):
    """Geplante Aufgaben aus cron/jobs.json: Name, Zeitplan, Beschreibung."""
    text = zip_text(zip_path, "cron/jobs.json", limit=200000)
    if not text:
        return {"error": "cron/jobs.json nicht gefunden"}
    try:
        jobs = json.loads(text).get("jobs", [])
    except Exception as exc:
        return {"error": f"jobs.json nicht lesbar: {exc}"}
    out = []
    for j in jobs:
        sched = j.get("schedule") or {}
        when = sched.get("display") or sched.get("expr") or ""
        prompt = (j.get("prompt") or "").strip()
        desc = prompt.split("\n")[0][:140] if prompt else ""
        out.append({"name": j.get("name", j.get("id", "?")), "when": when,
                    "desc": desc, "enabled": bool(j.get("enabled", True)),
                    "path": "cron/"})
    return {"jobs": out}


SYSTEMDATEN = [
    {"name": "Gesamtdatenbank", "desc": "Alle Gespräche, Verlauf und Einstellungen",
     "path": "state.db"},
    {"name": "Kanban-Boards", "desc": "Aufgaben-Boards und Notizen",
     "path": "kanban.db"},
    {"name": "Projekte-Register", "desc": "Projektliste und Zuordnungen",
     "path": "projects.db"},
    {"name": "Zwischenspeicher", "desc": "Kann bei Bedarf neu aufgebaut werden",
     "path": "cache/"},
    {"name": "Protokolle", "desc": "Technische Logdateien",
     "path": "logs/"},
    {"name": "Sicherheitskopien", "desc": "Automatische Sicherungen der Skills",
     "path": ".curator_backups/"},
    {"name": "Sperrdatei", "desc": "Wird automatisch neu erstellt",
     "path": "auth.lock"},
]


def catalog_system(zip_path):
    _, entries, _ = zip_listing(zip_path)
    names = {name for name, _s in entries}

    def present(path):
        return path in names or any(n.startswith(path) for n in names)

    return {"items": [dict(it) for it in SYSTEMDATEN if present(it["path"])]}


def catalog_listen(zip_path):
    """Installierte Programme aus flatpak-list.txt / dnf-userinstalled.txt."""
    flatpaks = []
    text = zip_text(zip_path, "flatpak-list.txt", limit=200000) or ""
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and parts[0]:
            flatpaks.append({"id": parts[0], "name": parts[1],
                             "version": parts[2]})
    dnf = []
    text = zip_text(zip_path, "dnf-userinstalled.txt", limit=500000) or ""
    for line in text.splitlines():
        m = re.match(r"^(.+?)-\d+:", line.strip())
        if m:
            dnf.append({"name": m.group(1)})
    return {"flatpaks": flatpaks, "dnf": dnf}


def _kv_lines(text, keys):
    out = {}
    for line in (text or "").splitlines():
        for k in keys:
            if line.startswith(k + "="):
                out[k] = line[len(k) + 1:].strip()
    return out


FRIENDLY_FILES = {
    "kde/kdeglobals": ("KDE-Oberfläche", "Farben, Schrift & Verhalten des Desktops"),
    "kde/plasmashellrc": ("Panel & Desktop-Layout", "Anordnung von Panel und Desktop"),
    "nextcloud-client/nextcloud.cfg": ("Nextcloud-Sync", "Sync-Ordner & Konto-Einstellungen"),
    "ssh/id_ed25519": ("Privater SSH-Schlüssel", "GitHub-Zugang — sehr geheim halten"),
    "ssh/id_ed25519.pub": ("Öffentlicher SSH-Schlüssel", "Für GitHub hinterlegt"),
    "ssh/known_hosts": ("Bekannte Server", "Vertrauenswürdige Server-Liste"),
    "secrets/hermes.env": ("Hermes-Geheimnisse", "API-Keys & Passwörter für Hermes"),
    "browser/firefox_key4.db": ("Firefox-Schlüsselbund", "Gespeicherte Passwörter & Zertifikate"),
    "configs/lsfg-vk/conf.toml": ("Lossless Scaling (lsfg-vk)", "Frame-Generation-Einstellungen"),
    "configs/liquidframes/config.toml": ("LiquidFrames", "Frame-Generation-Einstellungen"),
    "obsidian/obsidian.json": ("Obsidian-Registrierung", "Vault-Liste & App-Einstellungen"),
    "tdai-gateway.yaml": ("Speicher-Gateway-Config", "Steuert den TencentDB-Speicher"),
    "scripts/hermes-auto-backup.sh": ("Hermes-Backup (stündlich)", "Erstellt Hermes-, WebUI- und System-Backup"),
    "scripts/backup-suite.py": ("Backup Suite", "Diese Web-Oberfläche zum Prüfen & Wiederherstellen"),
    "scripts/backup-suite-launcher.sh": ("Backup Suite starten", "Öffnet die Backup Suite im Browser"),
    "local-bin/ktquant-m470-start": ("ktquant starten", "Startet das lokale LLM (Radiance/Docker)"),
    "local-bin/ktquant-m470-stop": ("ktquant stoppen", "Stoppt das lokale LLM"),
    "local-bin/camofox_search": ("Camofox-Suche", "Anti-Detect-Browser für Web-Recherche"),
}


HERMES_PATTERNS = ("hermes", "backup-suite", "ktquant", "camofox", "tdai",
                   "memorycore", "werkbank-nextcloud-sync", "kicoding-nextcloud-sync")


def _is_hermes_entry(entry):
    low = entry.lower()
    return any(p in low for p in HERMES_PATTERNS)


def catalog_system_friendly(view):
    """Freundliche Einträge für System-ZIP-Ordner (Name + Beschreibung).
    'hermes' = alles Hermes-eigene; 'dienste' = der Rest (PC/Nobara)."""
    def make(zip_path):
        _, entries, _ = zip_listing(zip_path)
        wanted = {
            "desktop": ("applications/", "configs/", "kde/", "nextcloud-client/"),
            "dienste": ("systemd-user/", "scripts/", "local-bin/"),
            "hermes": ("systemd-user/", "scripts/", "local-bin/", "memorycore-local/"),
            "zugang": ("ssh/",),
            "browser": ("browser/",),
            "obsidian": ("obsidian/",),
        }[view]
        exact = {"hermes": ("tdai-gateway.yaml", "secrets/hermes.env")}.get(view, ())
        out = []
        for entry, _s in sorted(entries):
            if entry.endswith("/") or not (entry.startswith(wanted) or entry in exact):
                continue
            if view == "hermes" and not _is_hermes_entry(entry):
                continue
            if view == "dienste" and _is_hermes_entry(entry):
                continue
            name, desc = FRIENDLY_FILES.get(entry, (None, None))
            if entry.startswith("memorycore-local/"):
                name = "Code-Patch: " + entry.split("/")[-1]
                desc = "Kleine Korrektur am Speicher-Code — ohne sie startet der Speicher nicht"
            elif entry.endswith(".desktop"):
                kv = _kv_lines(zip_text(zip_path, entry, limit=4000), ("Name", "Comment"))
                name = kv.get("Name", name or entry.split("/")[-1][:-8])
                desc = kv.get("Comment", desc or "")
            elif entry.endswith((".service", ".timer")):
                kv = _kv_lines(zip_text(zip_path, entry, limit=4000), ("Description",))
                name = kv.get("Description", name or entry.split("/")[-1])
                desc = desc or "Startet automatisch mit dem PC"
            if not name:
                base = entry.split("/")[-1]
                name = base.replace("-", " ").replace("_", " ").strip().capitalize()
                desc = desc or ""
            out.append({"name": name, "desc": desc, "path": entry})
        return {"items": out}
    return make


def catalog_tencentdb(zip_path):
    """TencentDB als EIN Eintrag: Daten aus dem Hermes-Backup, Gateway-Config
    & Code-Patches aus dem neuesten System-Backup."""
    base = os.path.basename(zip_path)
    friendly = {"instances": "Erinnerungen", "conversations": "Gesprächsverlauf",
                "records": "Aufzeichnungen", "profiles": "Profile"}
    data = [{"name": "TencentDB komplett", "desc": "Alle Erinnerungen & Verlauf",
             "file": base, "path": "tencentdb/"}]
    _, entries, _ = zip_listing(zip_path)
    counts = {}
    for entry, _s in entries:
        if entry.startswith("tencentdb/memory-tdai/"):
            parts = entry.split("/")
            if len(parts) > 2 and parts[2] in friendly:
                counts[parts[2]] = counts.get(parts[2], 0) + 1
    for name in ("instances", "conversations", "records", "profiles"):
        if counts.get(name):
            data.append({"name": friendly[name],
                         "desc": f"{counts[name]} Einträge",
                         "file": base, "path": f"tencentdb/memory-tdai/{name}/"})
    gateway = []
    try:
        sys_zips = sorted(f for f in os.listdir(BACKUP_DIR)
                          if f.startswith("hermes-system-") and f.endswith(".zip"))
    except OSError:
        sys_zips = []
    if sys_zips:
        sz = sys_zips[-1]
        gateway = [
            {"name": "Speicher-Gateway-Config", "desc": "Steuert den TencentDB-Speicher — gehört zu den Erinnerungen",
             "file": sz, "path": "tdai-gateway.yaml"},
            {"name": "Code-Patches", "desc": "Kleine Korrekturen am Speicher-Code — ohne sie startet der Speicher nicht",
             "file": sz, "path": "memorycore-local/"},
        ]
    return {"data": data, "gateway": gateway,
            "hermes": [{"name": "Interne Hermes-Erinnerung", "desc": "MEMORY.md + USER.md — interne Notizen des Agenten",
                        "file": base, "path": "memories/"}]
            if any(e.startswith("memories/") for e, _s in entries) else []}


CATALOG_VIEWS = {
    "sessions": catalog_sessions,
    "skills": catalog_skills,
    "plugins": catalog_plugins,
    "cron": catalog_cron,
    "systemdaten": catalog_system,
    "tencentdb": catalog_tencentdb,
    "listen": catalog_listen,
    "desktop": catalog_system_friendly("desktop"),
    "hermes": catalog_system_friendly("hermes"),
    "dienste": catalog_system_friendly("dienste"),
    "zugang": catalog_system_friendly("zugang"),
    "browser": catalog_system_friendly("browser"),
    "obsidian": catalog_system_friendly("obsidian"),
}


EXPLAIN = {
    "hermes": """<p><b>Was ist das?</b> Das ist ein Foto von Hermes selbst — dem KI-Assistenten auf diesem PC. Stündlich wird alles Wichtige von Hermes in eine einzelne Datei gepackt (eine ZIP-Datei). Stell dir vor: Jedes Mal, wenn du etwas änderst, wird ein neues Foto gemacht.</p>
<p><b>Was steckt drin?</b> Alle Einstellungen von Hermes, die Fähigkeiten (Skills), alle Gespräche (Sessions), die Erinnerungen (TencentDB) und die Erweiterungen (Plugins).</p>
<p><b>Was kann man wiederherstellen?</b> Entweder alles auf einmal — oder gezielt nur ein Teil: zum Beispiel nur die Gespräche, nur die Erinnerungen oder nur eine einzelne Fähigkeit. Du klickst dich durch die Liste und wählst aus, was du brauchst.</p>
<p><b>Wie läuft das?</b> Vollautomatisch, stündlich. Du musst nichts tun. Die Dateien liegen zusätzlich in der Nextcloud, damit sie auch auf einem neuen PC erreichbar sind.</p>""",
    "webui": """<p><b>Was ist das?</b> Das ist die Web-Oberfläche von Hermes — die Seite, die du im Browser öffnest, um mit Hermes zu chatten.</p>
<p><b>Was steckt drin?</b> Der komplette Quellcode der Seite plus ihre Einstellungen.</p>
<p><b>Was kann man wiederherstellen?</b> Die Seite komplett — zum Beispiel auf einem neuen PC, damit Hermes wieder im Browser erreichbar ist.</p>""",
    "system": """<p><b>Was ist das?</b> Das ist eine Momentaufnahme von allem Wichtigen am PC, was <b>nicht</b> zu Hermes gehört — also alles, was zum Betriebssystem und deinen Programmen gehört.</p>
<p><b>Was steckt drin?</b> Die Startprogramme des PCs (Dienste), deine eigenen Skripte, die SSH-Schlüssel (zum Anmelden bei GitHub), die Einstellungen vom Desktop und Browser, die Listen aller installierten Programme und die Speicher-Patches für Hermes.</p>
<p><b>Was kann man wiederherstellen?</b> Alles einzeln: zum Beispiel nur die SSH-Schlüssel, nur ein Startprogramm oder nur die Liste der installierten Programme, um sie auf einem neuen PC nachzuinstallieren.</p>
<p><b>Wichtig:</b> Alles, was zu Hermes gehört, findest du oben in der Kategorie „Hermes" — hier ist nur das, was zum PC selbst gehört.</p>""",
    "sync": """<p><b>Was ist das?</b> Dein PC hat einen eigenen Cloud-Speicher, der Nextcloud genannt wird. Darin liegt eine <b>zweite, immer aktuelle Kopie</b> deiner wichtigsten Daten. Stell dir vor: Du hast ein Buch, und daneben liegt ein zweites, exakt gleiches Buch. Jedes Mal, wenn du im ersten Buch eine Seite änderst, wird die Änderung automatisch auch ins zweite Buch übertragen — ohne dass du etwas tun musst.</p>
<p><b>Was steckt drin?</b> Fast alles, was du selbst benutzt: die Spiel-Profile und Mods von Amethyst, der Minecraft-Launcher (Prism), deine AppImages, die Daten deiner Flatpak-Programme, deine E-Mails (Mailcraft), deine Steam-Einstellungen, deine Obsidian-Notizen, deine Dokumente und die Einstellungen deines PCs.</p>
<p><b>Was kann man wiederherstellen?</b> Alles einzeln: ein Spielprofil, ein Programm, eine ganze Kategorie (zum Beispiel alles von Amethyst) — oder alles auf einmal. Vor jedem Wiederherstellen prüft die Suite, ob das Programm überhaupt installiert ist, und sagt dir, wie du es installieren kannst, falls nicht.</p>
<p><b>Wie läuft das?</b> Jede Stunde schaut der PC nach: „Hat sich etwas geändert?" Nur wenn sich etwas geändert hat, wird etwas kopiert. Wenn nichts Neues ist, passiert gar nichts. Die Kopie ist also immer aktuell — anders als die ZIP-Backups, die nur ein Foto zu einem bestimmten Zeitpunkt sind.</p>
<p><b>Warum ist das nützlich?</b> Wenn der PC kaputt geht oder du einen neuen kaufst, liegen deine Daten trotzdem noch in der Nextcloud. Du holst sie einfach zurück — einzeln oder komplett. Und weil die Kopie immer aktuell ist, verlierst du höchstens die Arbeit der letzten Stunde.</p>""",
    "programme": """<p><b>Was ist das?</b> Hier stehen alle Programme auf diesem PC — sortiert nach der Art, wie sie installiert werden (Flatpak, AppImage, pip …).</p>
<p><b>Die zwei Buttons:</b> <b>„Programm frisch installieren"</b> holt die neueste Version direkt aus dem Internet — nie ein altes Paket aus dem Backup. <b>„Daten wiederherstellen"</b> holt nur deine eigenen Daten zurück (Einstellungen, Profile, Notizen). Hermes hat zusätzlich einen <b>Update</b>-Schalter.</p>
<p><b>Unten bei „Daten"</b> findest du die Ordner, wie du sie im Dateimanager siehst — nur gesicherte Inhalte lassen sich wiederherstellen.</p>""",
    "mirror": """<p><b>Was ist das?</b> Eine zweite Kopie aller ZIP-Backups auf einer zweiten Festplatte im PC. Die erste Kopie liegt in der Nextcloud — diese zweite Kopie liegt zusätzlich auf der zweiten Platte, falls die erste mal nicht erreichbar ist.</p>
<p><b>Wie läuft das?</b> Stündlich wird geprüft, ob es neue Backups gibt. Nur wenn es neue gibt, werden sie auf die zweite Platte kopiert.</p>""",
}


def explain_box(key):
    if key not in EXPLAIN:
        return ""
    return ('<details class="explain"><summary>❓ Was ist das? (einfach erklärt)</summary>'
            f'<div class="explain-body">{EXPLAIN[key]}</div></details>')


def obsidian_vaults():
    """Vaults live aus obsidian.json lesen (13e)."""
    path = os.path.join(HOME, ".var", "app", "md.obsidian.Obsidian", "config",
                        "obsidian", "obsidian.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return []
    out = []
    for v in data.get("vaults", {}).values():
        vp = v.get("path", "")
        if not vp:
            continue
        size = "—"
        try:
            r = subprocess.run(["du", "-sb", vp], capture_output=True, text=True, timeout=15)
            if r.returncode == 0:
                size = human_size(int(r.stdout.split()[0]))
        except Exception:
            pass
        out.append({"name": os.path.basename(vp.rstrip("/")), "path": vp,
                    "size": size, "open": bool(v.get("open"))})
    return sorted(out, key=lambda x: x["name"])


def pc_tree_html():
    """PC-Baum (13c): eine Ober-Kategorie — Programme nach Installationsart,
    Daten wie im Dateimanager (Festplatten → Luzcile → Ordner)."""
    prog_html = ""
    for group_key, group_title, group_desc in PROGRAM_GROUPS:
        members = [p for p in PROGRAMS if p["install_type"] == group_key]
        if not members:
            continue
        rows = ""
        for p in members:
            try:
                status = p["status"]()
            except Exception:
                status = "unbekannt"
            upd = ('<button class="btn small" onclick="installProgram(\'' + p["key"] +
                   '\', false, true)">⬆️ Update</button>') if p.get("update") else ""
            rows += f"""<div class="row">
  <div class="row-main">
    <span class="fname"><span class="icon">{p.get('icon', '🧩')}</span> {html.escape(p['name'])}</span>
    <span class="fmeta">{html.escape(p.get('desc', ''))} · Daten: {html.escape(p.get('data', ''))} · {html.escape(status)}</span>
  </div>
  <div class="row-btns">
    <button class="btn small" onclick="installProgram('{p['key']}', {str(p.get('root', False)).lower()}, false)">📥 Programm frisch installieren</button>
    {upd}
    <button class="btn small" onclick="startJob('/api/restore-program-data', {{program: '{p['key']}', dry_run: dryRun()}})">💾 Daten wiederherstellen</button>
  </div>
</div>"""
            if p["key"] == "obsidian":
                for v in obsidian_vaults():
                    rows += f"""<div class="row" style="padding-left:24px">
  <div class="row-main">
    <span class="fname">🗂️ {html.escape(v['name'])}</span>
    <span class="fmeta">{html.escape(v['path'])} · {v['size']}{' · geöffnet' if v['open'] else ''}</span>
  </div>
  <div class="row-btns">
    <button class="btn small" onclick="startJob('/api/restore-sync', {{target: 'obsidian-vault', dry_run: dryRun()}})">💾 Daten wiederherstellen</button>
  </div>
</div>"""
        prog_html += f"""<div class="tnode" style="padding-left:0">
  <button class="chev" onclick="toggleChildren(this)">▸</button>
  <span class="icon">{group_title.split()[0]}</span><span class="tname">{html.escape(group_title)}</span>
  <span class="tmeta">{html.escape(group_desc)} · {len(members)} Programme</span>
</div>
<div class="tchildren" hidden>
{rows}
</div>"""

    sys_zips = scan_zips("system")
    sys_zip = sys_zips[0]["name"] if sys_zips else None
    werkbank_link = os.readlink(os.path.join(HOME, "Werkbank")) if os.path.islink(os.path.join(HOME, "Werkbank")) else "—"

    def daten_row(name, meta, btn=""):
        return f"""<div class="row" style="padding-left:24px">
  <div class="row-main">
    <span class="fname">📁 {html.escape(name)}</span>
    <span class="fmeta">{html.escape(meta)}</span>
  </div>
  <div class="row-btns">{btn}</div>
</div>"""

    def sync_btn(key):
        return (f'<button class="btn small" onclick="startJob(\'/api/restore-sync\', '
                f'{{target: \'{key}\', dry_run: dryRun()}})">💾 Daten wiederherstellen</button>')

    daten = daten_row("Arbeitsfläche", "nicht gesichert") + \
        daten_row("Dokumente", "gesichert (Nextcloud-Sync)", sync_btn("dokumente")) + \
        daten_row("Downloads", "nicht gesichert") + \
        daten_row("Musik", "nicht gesichert") + \
        daten_row("Bilder", "nicht gesichert") + \
        daten_row("Videos", "nicht gesichert") + \
        (daten_row("Anwendungen", "gesichert (System-Backup)",
                   f'<button class="btn small" onclick="startJob(\'/api/restore-zip-files\', {{file: \'{sys_zip}\', paths: [\'applications/\'], dry_run: dryRun()}})">💾 Daten wiederherstellen</button>')
         if sys_zip else daten_row("Anwendungen", "kein System-Backup")) + \
        daten_row("Persönlicher Ordner", "nicht gesichert") + \
        daten_row("Werkbank", f"live über Nextcloud-Client · Symlink → {werkbank_link}") + \
        daten_row("Nextcloud Luzcile", "live synchronisiert (alle Sync-Ziele darunter)") + \
        daten_row("Nextcloud Zam", "nicht gesichert")
    if os.path.isdir(MIRROR_DIR):
        daten += daten_row("Festplatte (2. Platte) → hermes-backup", "Zweitkopie der ZIPs")
    return f"""<details class="section" open>
  <summary>🖥️ PC — {html.escape(PC_NAME)} <span class="meta">— Programme frisch installieren, nur Nutzerdaten wiederherstellen</span></summary>
  {explain_box('programme')}
  <div class="tnode" style="padding-left:0">
    <button class="chev" onclick="toggleChildren(this)">▸</button>
    <span class="icon">🧩</span><span class="tname">Programme</span>
    <span class="tmeta">sortiert nach Installationsart — immer neueste Version aus dem Internet</span>
  </div>
  <div class="tchildren" hidden>
  {prog_html}
  </div>
  <div class="tnode" style="padding-left:0">
    <button class="chev" onclick="toggleChildren(this)">▸</button>
    <span class="icon">📁</span><span class="tname">Daten</span>
    <span class="tmeta">Festplatten → Luzcile → Ordner, wie im Dateimanager</span>
  </div>
  <div class="tchildren" hidden>
  {daten}
  </div>
</details>"""


def render_html():
    now = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
    sections = []

    def zip_section(kind, title, note):
        items = scan_zips(kind)
        rows = ""
        for it in items:
            extra = ""
            if kind == "hermes":
                extra = f"""<button class="btn small" onclick="startJob('/api/restore-zip-files', {{file: '{html.escape(it['name'], quote=True)}', paths: ['sessions/'], dry_run: dryRun()}})">Nur Sessions</button>"""
            rows += f"""<div class="row">
  <div class="row-main">
    <span class="fname"><button class="chev" onclick="toggleTree('zip', '{html.escape(it['name'], quote=True)}', '{kind}', '{it['mtime'].strftime('%d.%m.%Y %H:%M')}')">▸</button> {html.escape(it['name'])}</span>
    <span class="fmeta">{it['mtime'].strftime('%d.%m.%Y %H:%M')} · {human_size(it['size'])}</span>
  </div>
  <div class="row-btns">
    <button class="btn small" onclick="browse('zip', '{html.escape(it['name'], quote=True)}', '')">📂 Durchsuchen</button>
    {extra}
    <button class="btn small" onclick="startJob('{restore_url(kind)}', {{file: '{html.escape(it['name'], quote=True)}', dry_run: dryRun()}})">Komplett</button>
  </div>
</div>
<div class="tree" id="tree-zip-{re.sub(r'[^a-zA-Z0-9]', '_', it['name'])}" hidden></div>"""
        if not rows:
            rows = '<div class="empty">Keine Versionen vorhanden.</div>'
        sections.append(f"""<details class="section">
  <summary>{title} <span class="meta">— {len(items)} Versionen · {note}</span>
  <span class="badge {'ok' if items else 'bad'}">{'✓ vorhanden' if items else '✘ fehlt'}</span></summary>
  {explain_box(kind)}
  {rows}
</details>""")

    def restore_url(kind):
        return "/api/restore" if kind == "hermes" else "/api/restore-zip"

    sections.append(pc_tree_html())
    zip_section("hermes", "💾 Hermes-Backup", "Konfiguration, Skills, Sessions, TencentDB")
    zip_section("webui", "🌐 WebUI-Backup", "hermes-webui Quellcode + Config")
    zip_section("system", "⚙️ System-Backup", "Units, Skripte, Patches, SSH, Browser, Listen")

    cat_html = ""
    for cat in SYNC_CATEGORIES:
        members = []
        for key in cat["members"]:
            t = TARGET_BY_KEY[key]
            exists = os.path.isdir(t["src"])
            members.append(f"""<div class="row">
  <div class="row-main">
    <span class="fname"><button class="chev" onclick="toggleTree('sync', '{t['key']}')">▸</button> {html.escape(t['name'])}</span>
    <span class="fmeta">{html.escape(t['desc'])} · {disk_size(t['src']) if exists else 'fehlt'}</span>
  </div>
  <div class="row-btns">
    <button class="btn small" onclick="browseSync('{t['key']}', '')">📂 Durchsuchen</button>
    <button class="btn small" onclick="startJob('/api/restore-sync', {{target: '{t['key']}', dry_run: dryRun()}})">Komplett</button>
  </div>
</div>
<div class="tree" id="tree-sync-{re.sub(r'[^a-zA-Z0-9]', '_', t['key'])}" hidden></div>""")
        cat_html += f"""<div class="tnode" style="padding-left:0">
  <button class="chev" onclick="toggleChildren(this)">▸</button>
  <span class="icon">{cat['icon']}</span><span class="tname">{html.escape(cat['title'])}</span>
  <span class="tmeta">{html.escape(cat['desc'])} · {len(cat['members'])} Ziele</span>
  <button class="btn small" onclick="startJob('/api/restore-sync-category', {{category: '{cat['key']}', dry_run: dryRun()}})">↺ Alles wiederherstellen</button>
</div>
<div class="tchildren" hidden>
{chr(10).join(members)}
</div>"""
    sections.append(f"""<details class="section">
  <summary>☁️ Nextcloud-Sync <span class="meta">— {len(SYNC_TARGETS)} Ziele in {len(SYNC_CATEGORIES)} Kategorien, stündlich mit Änderungsprüfung</span>
  <span class="badge ok">✓ {sum(1 for t in SYNC_TARGETS if os.path.isdir(t['src']))}/{len(SYNC_TARGETS)} da</span></summary>
  {explain_box('sync')}
  {cat_html}
</details>""")

    mirror = load_json(MIRROR_STATUS_FILE)
    n_mirror = 0
    if os.path.isdir(MIRROR_DIR):
        n_mirror = len([f for f in os.listdir(MIRROR_DIR)
                        if f.startswith("hermes-") and f.endswith(".zip")])
    sections.append(f"""<details class="section">
  <summary>💽 Zweitkopie (2. Platte) <span class="meta">— {n_mirror} ZIPs · Status: {html.escape(str(mirror.get('status', '—')))} · Letzter Erfolg: {fmt_ts(mirror.get('last_success'))}</span></summary>
  {explain_box('mirror')}
  <div class="row"><div class="row-main">
    <span class="fname">{html.escape(MIRROR_DIR)}</span>
    <span class="fmeta">Dauer des letzten Laufs: {fmt_duration(mirror.get('duration_seconds'))}</span>
  </div></div>
</details>""")

    return PAGE_TEMPLATE.format(
        now=now, sections="\n".join(sections), port=PORT,
        zip_categories=json.dumps(ZIP_CATEGORIES, ensure_ascii=False),
        backup_dir=html.escape(BACKUP_DIR),
        chips=" ".join([
            f"<span class='chip'>💾 Hermes: <b>{len(scan_zips('hermes'))}</b> Versionen</span>",
            f"<span class='chip'>🌐 WebUI: <b>{len(scan_zips('webui'))}</b></span>",
            f"<span class='chip'>⚙️ System: <b>{len(scan_zips('system'))}</b></span>",
            f"<span class='chip'>☁️ Sync-Ziele: <b>{sum(1 for t in SYNC_TARGETS if os.path.isdir(t['src']))}/{len(SYNC_TARGETS)}</b></span>",
            f"<span class='chip'>💽 Zweitkopie: <b>{n_mirror}</b> ZIPs</span>",
        ]))


def main():
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    server.daemon_threads = True
    print(f"Backup Suite läuft auf http://127.0.0.1:{PORT}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()