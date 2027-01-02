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
import sys
import tempfile
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HOME = os.path.expanduser("~")
NC = os.path.join(HOME, "Nextcloud Luzcile")
NC_BACKUP = os.path.join(NC, "Backup suite")
BACKUP_DIR = os.path.join(NC_BACKUP, "hermes")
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
     "was": "Die Einstellungen von Amethyst selbst (amethyst.ini, Handler, Sprachen, Logs, Download-Cache).",
     "macht": "Stellt die Amethyst-Einstellungen wieder her, damit der Mod-Manager wie vorher arbeitet.",
     "beinhaltet": "amethyst.ini, Handler-Konfiguration, Sprachen, Logs und Download-Cache.",
     "src": os.path.join(NC_BACKUP, "amethyst", "config"),
     "dst": os.path.join(HOME, ".config", "AmethystModManager"), "flags": ["--delete"]},
    {"key": "amethyst-share", "name": "Amethyst-Share",
     "desc": "Daten & Zwischenspeicher des Mod-Managers",
     "was": "Gemeinsame Amethyst-Daten (freigegebene Konfigurationen und Zwischenspeicher).",
     "macht": "Stellt die gemeinsamen Amethyst-Daten wieder her.",
     "beinhaltet": "Freigegebene Konfigurationen und Zwischenspeicher des Mod-Managers.",
     "src": os.path.join(NC_BACKUP, "amethyst", "share"),
     "dst": os.path.join(HOME, ".local", "share", "AmethystModManager"), "flags": ["--delete"]},
    {"key": "amethyst-flatpak", "name": "Amethyst-Flatpak-Daten",
     "desc": "Gesamte Daten des Amethyst-Flatpaks (ohne Cache)",
     "was": "Die Daten des Amethyst-Flatpak-Programms (lokaler Speicher, ohne Cache).",
     "macht": "Stellt den lokalen Speicher des Amethyst-Flatpaks wieder her.",
     "beinhaltet": "Gesamte Daten des Amethyst-Flatpaks (ohne Cache).",
     "src": os.path.join(NC_BACKUP, "amethyst", "flatpak-data"),
     "dst": os.path.join(HOME, ".var", "app", "io.github.Amethyst.ModManager", "data"),
     "flags": ["--delete", "--exclude", "cache/"]},
    {"key": "games", "name": "Amethyst Games (Profile + aktive Mods)",
     "desc": "Installierte Spiele & aktive Mods (Fallout 4, Starfield, …)",
     "was": "Die gemoddeten Spiel-Profile mit allen aktiven Mods und Einstellungen.",
     "macht": "Stellt die Mod-Profile jedes Spiels wieder her — einzeln pro Spiel oder alle zusammen.",
     "beinhaltet": "Je Spiel: Mods, Profile, Deploy-Status und Einstellungen (Fallout 4, Starfield, Monster Hunter Wilds, …).",
     "src": os.path.join(NC_BACKUP, "amethyst", "games"),
     "dst": os.path.join(HOME, "Games", "Amethyst"), "flags": ["--delete"]},
    {"key": "prism", "name": "Prism Launcher (Minecraft-Instanzen)",
     "desc": "Minecraft-Instanzen, Mods & Welten",
     "was": "Deine Minecraft-Instanzen mit ihren Mods, Einstellungen und gespeicherten Welten.",
     "macht": "Stellt alle Minecraft-Instanzen wieder her, damit du sofort weiterspielen kannst.",
     "beinhaltet": "Alle Instanzen mit Mods, Einstellungen und Welten.",
     "src": os.path.join(NC_BACKUP, "prism-launcher", "data"),
     "dst": os.path.join(HOME, ".var", "app", "org.prismlauncher.PrismLauncher", "data"),
     "flags": ["--delete"]},
    {"key": "mailcraft-files", "name": "Mailcraft (Konto-Dateien)",
     "desc": "E-Mail-Konten & Nachrichten-Archive",
     "was": "Deine E-Mail-Konten und Nachrichten-Archive des E-Mail-Clients Mailcraft.",
     "macht": "Stellt deine E-Mail-Konten und Nachrichten wieder her.",
     "beinhaltet": "Die Konto-Dateien (z. B. luzcile-buys@luzcile.de) mit Nachrichten-Archiven.",
     "src": os.path.join(NC_BACKUP, "mailcraft", "files"),
     "dst": os.path.join(HOME, "Dokumente", "MailCraft Files"), "flags": ["--delete"]},
    {"key": "mailcraft-share", "name": "Mailcraft (Share)",
     "desc": "Daten & Einstellungen des E-Mail-Clients",
     "was": "Die Daten und Einstellungen des E-Mail-Clients Mailcraft.",
     "macht": "Stellt die Mailcraft-Einstellungen wieder her.",
     "beinhaltet": "Daten und Einstellungen des E-Mail-Clients.",
     "src": os.path.join(NC_BACKUP, "mailcraft", "share"),
     "dst": os.path.join(HOME, ".local", "share", "mailcraft"), "flags": ["--delete"]},
    {"key": "steam", "name": "Steam-Userdata",
     "desc": "Spiel-Einstellungen, Controller-Configs & Screenshots",
     "was": "Deine Steam-Einstellungen: Spiel-Einstellungen, Controller-Konfigurationen und Screenshots.",
     "macht": "Stellt deine Steam-Einstellungen wieder her (die Spiele selbst lädst du über Steam neu).",
     "beinhaltet": "Spiel-Einstellungen, Controller-Configs und Screenshots.",
     "src": os.path.join(NC_BACKUP, "steam", "userdata"),
     "dst": os.path.join(HOME, ".local", "share", "Steam", "userdata"), "flags": []},
    {"key": "obsidian-vault", "name": "Obsidian-Vault",
     "desc": "Notizen, Plugins & Workspace-Einstellungen",
     "was": "Dein Obsidian-Vault (z. B. Torbens-Vault) mit allen Notizen, Plugins und der Arbeitsplatz-Anordnung.",
     "macht": "Stellt den kompletten Vault wieder her, inkl. Plugins und Einstellungen.",
     "beinhaltet": "Alle Notizen, Plugins, Workspace-Einstellungen und das .obsidian-Verzeichnis.",
     "src": os.path.join(NC_BACKUP, "obsidian-vault"),
     "dst": os.path.join(HOME, "Dokumente", "obsidian", "Torbens-Vault"), "flags": ["--delete"]},
    {"key": "dokumente", "name": "Dokumente",
     "desc": "Eigene Dokumente (ohne MailCraft Files)",
     "was": "Deine eigenen Dokumente aus dem Ordner Dokumente.",
     "macht": "Stellt alle Dokumente wieder her.",
     "beinhaltet": "Alle Dateien im Ordner Dokumente (ohne MailCraft Files).",
     "src": os.path.join(NC_BACKUP, "dokumente"),
     "dst": os.path.join(HOME, "Dokumente"),
     "flags": ["--delete", "--exclude", "MailCraft Files/"]},
    {"key": "config", "name": "App-Configs (~/.config)",
     "desc": "Einstellungen aller Anwendungen (ohne Cache)",
     "was": "Die Einstellungen aller Anwendungen im Ordner .config (ohne Cache).",
     "macht": "Stellt die App-Einstellungen wieder her, damit Programme wie vorher aussehen und arbeiten.",
     "beinhaltet": "Einstellungen aller Anwendungen (ohne Cache).",
     "src": os.path.join(NC_BACKUP, "config"),
     "dst": os.path.join(HOME, ".config"), "flags": []},
    {"key": "appimages", "name": "AppImages",
     "desc": "Tragbare Programme (Unsloth, LiquidFrames, …)",
     "was": "Tragbare Programme als einzelne Dateien (Unsloth, LiquidFrames, Goverlay, …) — die Datei IST das Programm.",
     "macht": "Stellt die AppImage-Dateien wieder her; frisch installieren lädt die neueste Version von GitHub.",
     "beinhaltet": "Alle AppImage-Dateien aus dem Ordner AppImages.",
     "src": os.path.join(NC_BACKUP, "appimages"),
     "dst": os.path.join(HOME, "AppImages"), "flags": ["--delete"]},
    {"key": "flatpak-data", "name": "Flatpak-Daten (alle Apps)",
     "desc": "Nutzerdaten aller Flatpaks (ohne Cache)",
     "was": "Die Nutzerdaten aller Flatpak-Programme (ohne Cache).",
     "macht": "Stellt die Daten aller Flatpak-Programme wieder her — nur nach Prüfung, ob die Programme installiert sind.",
     "beinhaltet": "Nutzerdaten aller Flatpaks (ohne Cache).",
     "src": os.path.join(NC_BACKUP, "flatpak-data"),
     "dst": os.path.join(HOME, ".var", "app"), "flags": ["SPECIAL"]},
    {"key": "desktop", "name": "Schreibtisch",
     "desc": "Dateien auf dem Schreibtisch",
     "was": "Dein Schreibtisch-Ordner mit losen Dateien.",
     "macht": "Stellt die Schreibtisch-Dateien wieder her — einzeln oder alle.",
     "beinhaltet": "Alle Dateien auf dem Schreibtisch.",
     "src": os.path.join(NC_BACKUP, "desktop"),
     "dst": os.path.join(HOME, "Schreibtisch"), "flags": ["--delete"]},
    {"key": "downloads", "name": "Downloads",
     "desc": "Heruntergeladene Dateien",
     "was": "Dein Download-Ordner für heruntergeladene Dateien.",
     "macht": "Stellt heruntergeladene Dateien wieder her — einzeln oder alle.",
     "beinhaltet": "Alle Dateien im Download-Ordner.",
     "src": os.path.join(NC_BACKUP, "downloads"),
     "dst": os.path.join(HOME, "Downloads"), "flags": ["--delete"]},
    {"key": "musik", "name": "Musik",
     "desc": "Musikdateien",
     "was": "Deine Musikdateien.",
     "macht": "Stellt deine Musik wieder her — einzeln oder alle.",
     "beinhaltet": "Alle Musikdateien.",
     "src": os.path.join(NC_BACKUP, "musik"),
     "dst": os.path.join(HOME, "Musik"), "flags": ["--delete"]},
    {"key": "bilder", "name": "Bilder",
     "desc": "Bilder und Fotos",
     "was": "Deine Bilder und Fotos.",
     "macht": "Stellt deine Bilder wieder her — einzeln oder alle.",
     "beinhaltet": "Alle Bilder und Fotos (inkl. Bildschirmfotos, Screenshots).",
     "src": os.path.join(NC_BACKUP, "bilder"),
     "dst": os.path.join(HOME, "Bilder"), "flags": ["--delete"]},
    {"key": "videos", "name": "Videos",
     "desc": "Videodateien",
     "was": "Deine Videos (inkl. Bildschirmaufnahmen).",
     "macht": "Stellt deine Videos wieder her — einzeln oder alle.",
     "beinhaltet": "Alle Videodateien (inkl. Bildschirmaufnahmen).",
     "src": os.path.join(NC_BACKUP, "videos"),
     "dst": os.path.join(HOME, "Videos"), "flags": ["--delete"]},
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
    {"key": "persoenlich", "icon": "📂", "title": "Persönliche Ordner", "desc": "Schreibtisch, Downloads, Musik, Bilder, Videos",
     "members": ["desktop", "downloads", "musik", "bilder", "videos"]},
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
     "was": "Ein Linux-nativer Mod-Manager für diverse Spiele, mit Unterstützung für Nexus Mods (nxm://-Links), Thunderstore und Wabbajack.",
     "macht": "Verwaltet Mods, Profile und die Installation in die Spiele; die Daten-Wiederherstellung stellt Profile, aktive Mods und Einstellungen wieder her.",
     "beinhaltet": "Profile, aktive Mods und Einstellungen aller Spiele (Fallout 4, Starfield, …) sowie Amethyst-Config, Share und Flatpak-Daten.",
     "status": _prog_amethyst_status},
    {"key": "prism", "name": "Prism Launcher", "icon": "⛏️",
     "install_type": "flatpak", "root": False,
     "desc": "Minecraft-Launcher mit eigenen Instanzen",
     "data": "Minecraft-Instanzen (Prism-Daten)",
     "was": "Ein Launcher für Minecraft, mit dem du eigene Spiel-Instanzen mit verschiedenen Versionen und Mods betreiben kannst.",
     "macht": "Startet und verwaltet deine Minecraft-Instanzen; die Daten-Wiederherstellung stellt Instanzen, Mods und Welten wieder her.",
     "beinhaltet": "Alle Minecraft-Instanzen mit ihren Mods, Einstellungen und gespeicherten Welten.",
     "status": _prog_prism_status},
    {"key": "obsidian", "name": "Obsidian", "icon": "📝",
     "install_type": "flatpak", "root": False,
     "desc": "Notizen-App mit Vaults (z. B. Torbens-Vault)",
     "data": "Vaults + App-Einstellungen",
     "was": "Eine Notizen-App, in der du deine Notizen in sogenannten Vaults (Ordnern) sammelst und verlinkst.",
     "macht": "Zeigt und bearbeitet deine Notizen; die Daten-Wiederherstellung stellt Vaults, Plugins und Einstellungen wieder her.",
     "beinhaltet": "Deine Vaults (z. B. Torbens-Vault) mit allen Notizen, Plugins und der Arbeitsplatz-Anordnung.",
     "status": _prog_obsidian_status},
    {"key": "hermes", "name": "Hermes", "icon": "🧠",
     "install_type": "andere", "root": False, "update": True,
     "desc": "KI-Assistent (CLI + Desktop-App) — Programm frisch installieren, Daten separat",
     "data": "Config, Skills, Sessions, Erinnerungen (TencentDB), Plugins, Cronjobs",
     "was": "Dein KI-Assistent, der dir im Chat hilft, Dateien bearbeitet und Aufgaben auf dem PC erledigt.",
     "macht": "Antwortet auf deine Fragen, führt Befehle aus und merkt sich deine Projekte; die Daten-Wiederherstellung stellt Erinnerungen, Sessions, Skills und Einstellungen wieder her.",
     "beinhaltet": "Konfiguration, Skills, Sessions, Erinnerungen (TencentDB), Plugins, geplante Aufgaben, Gateway/Patches und die WebUI.",
     "status": _prog_hermes_status},
    {"key": "ktquant", "name": "ktquant (Radiance)", "icon": "⚡",
     "install_type": "andere", "root": False,
     "desc": "Lokales LLM über Radiance/Docker — Startmenü-Buttons ktquant-m470-start/-stop",
     "data": "Start-/Stop-Skripte (aus System-ZIP)",
     "was": "Ein lokales Sprachmodell, das auf deinen beiden Grafikkarten läuft (Radiance in einem Docker-Container).",
     "macht": "Liefert die KI-Antworten für Hermes; die Daten-Wiederherstellung stellt nur die Start-/Stop-Skripte wieder her (das Modell wird frisch geladen).",
     "beinhaltet": "Die Start-, Stop-, Wechsel- und Update-Skripte für ktquant.",
     "status": _prog_ktquant_status},
    {"key": "corespread", "name": "corespread", "icon": "🧵",
     "install_type": "andere", "root": False,
     "desc": "Verteilt die CPU-Last von Spielen auf alle Kerne",
     "data": "Projektordner (live über Nextcloud)",
     "was": "Ein kleines Hilfsprogramm, das die Arbeit von Spielen gleichmäßig auf alle CPU-Kerne verteilt.",
     "macht": "Startet Spiele so, dass sie schneller laufen; die Daten liegen live in der Nextcloud (Werkbank).",
     "beinhaltet": "Der Projektordner mit Quellcode und Einstellungen (live synchronisiert).",
     "status": _prog_corespread_status},
    {"key": "chatterbox", "name": "Chatterbox-TTS", "icon": "🔊",
     "install_type": "andere", "root": False,
     "desc": "Lokale Text-zu-Sprache (TTS) als eigener Dienst",
     "data": "Projektordner (live über Nextcloud)",
     "was": "Ein Programm, das Text in gesprochene Sprache umwandelt — lokal auf deinem PC.",
     "macht": "Liest Texte als Audio vor; die Daten liegen live in der Nextcloud (Werkbank).",
     "beinhaltet": "Der Projektordner mit Server und Einstellungen (live synchronisiert).",
     "status": _prog_chatterbox_status},
    {"key": "esphome", "name": "ESPHome", "icon": "📡",
     "install_type": "andere", "root": False,
     "desc": "Firmware-Tool für ESP32/ESP8266-Sensoren (z. B. Begonie-Licht)",
     "data": "Konfigurationen (live über Nextcloud)",
     "was": "Ein Werkzeug, mit dem du kleine Sensor-Geräte (ESP32) für Home Assistant programmierst.",
     "macht": "Erstellt und lädt die Software für deine Sensoren; die Konfigurationen liegen live in der Nextcloud (Werkbank).",
     "beinhaltet": "Deine ESPHome-Konfigurationen (z. B. Begonie-Licht-Sensor).",
     "status": _prog_esphome_status},
    {"key": "brave", "name": "Brave Browser", "icon": "🦁",
     "install_type": "dnf", "root": True,
     "desc": "Webbrowser (RPM) — Profil mit Lesezeichen, Addons, Verlauf",
     "data": "Browser-Profil (~/.config/BraveSoftware)",
     "was": "Ein Webbrowser mit eingebautem Werbeblocker.",
     "macht": "Wird frisch per dnf installiert; die Daten-Wiederherstellung stellt dein Profil mit Lesezeichen, Addons und Verlauf wieder her.",
     "beinhaltet": "Dein komplettes Brave-Profil (Lesezeichen, Addons, Verlauf, Einstellungen).",
     "status": lambda: "installiert" if shutil.which("brave-browser") else "FEHLT"},
    {"key": "mailcraft", "name": "Mailcraft", "icon": "✉️",
     "install_type": "dnf", "root": True,
     "desc": "E-Mail-Client — Konten und Nachrichten-Archive",
     "data": "Konto-Dateien + Share (~/.local/share/mailcraft)",
     "was": "Ein E-Mail-Client für deine Postfächer.",
     "macht": "Wird frisch per dnf installiert; die Daten-Wiederherstellung stellt Konten und Nachrichten-Archive wieder her.",
     "beinhaltet": "Deine E-Mail-Konten, Nachrichten-Archive und Einstellungen.",
     "status": lambda: "installiert" if shutil.which("mailcraft") else "FEHLT"},
    {"key": "librewolf", "name": "LibreWolf", "icon": "🐺",
     "install_type": "dnf", "root": True,
     "desc": "Webbrowser (RPM) — Profil mit Lesezeichen, Addons, Verlauf",
     "data": "Browser-Profil (~/.config/librewolf)",
     "was": "Ein Firefox-basierter Webbrowser mit starker Privatsphäre.",
     "macht": "Wird frisch per dnf installiert; die Daten-Wiederherstellung stellt dein Profil mit Lesezeichen, Addons und Verlauf wieder her.",
     "beinhaltet": "Dein komplettes LibreWolf-Profil (Lesezeichen, Addons, Verlauf, Einstellungen).",
     "status": lambda: "installiert" if shutil.which("librewolf") else "FEHLT"},
]
PROGRAM_BY_KEY = {p["key"]: p for p in PROGRAMS}

# Generische Flatpak-Programme (23): alle installierten Flatpaks außer den
# kuratierten (amethyst/prism/obsidian) — frisch aus Flathub, Daten aus der
# flatpak-data-Kopie in der Nextcloud (inkl. Browser wie Librewolf).
CURATED_FLATPAK_IDS = {"io.github.Amethyst.ModManager",
                       "org.prismlauncher.PrismLauncher", "md.obsidian.Obsidian"}

def installed_flatpaks():
    try:
        out = subprocess.run(["flatpak", "list", "--app", "--columns=application,name"],
                             capture_output=True, text=True, timeout=20).stdout
    except Exception:
        return []
    apps = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0] and parts[0] not in CURATED_FLATPAK_IDS:
            apps.append({"id": parts[0], "name": parts[1]})
    return sorted(apps, key=lambda a: a["name"].lower())

def flatpak_program_entry(app):
    fid = app["id"]
    return {"key": f"flatpak-{fid}", "name": app["name"], "icon": "📦",
            "install_type": "flatpak", "root": False, "flatpak_id": fid,
            "desc": f"Flatpak-App ({fid})",
            "data": f"Flatpak-Daten (~/.var/app/{fid})",
            "was": f"{app['name']} als Flatpak-App.",
            "macht": "Wird frisch aus Flathub installiert; die Daten-Wiederherstellung stellt Profil, Einstellungen und lokale Dateien wieder her.",
            "beinhaltet": "Deine Flatpak-Daten (Profil, Einstellungen, lokale Dateien) aus der Nextcloud-Kopie.",
            "status": (lambda fid=fid: "installiert" if _flatpak_installed(fid) else "FEHLT")}

def _restore_flatpak_data_dir(flatpak_id, dry_run=False):
    src = os.path.join(NC_BACKUP, "flatpak-data", flatpak_id)
    dst = os.path.join(HOME, ".var", "app", flatpak_id)
    if not os.path.isdir(src):
        job_note(f"  Keine Flatpak-Daten-Kopie für {flatpak_id} ({src})")
        return False
    job_note(f"  {src} → {dst}")
    if dry_run:
        return True
    try:
        shutil.copytree(src, dst, dirs_exist_ok=True)
        return True
    except OSError as e:
        job_note(f"  FEHLER beim Kopieren: {e}")
        return False

def _install_dnf_package(pkg, dry_run=False, sudo_password=None):
    if dry_run:
        job_note(f"DRY-RUN: würde ausführen: sudo -S -p '' dnf install -y {pkg}")
        return True
    if not sudo_password:
        job_note("FEHLER: Root-Passwort fehlt — Installation abgebrochen")
        return False
    return run_cmd_stream(["sudo", "-S", "-p", "", "dnf", "install", "-y", pkg],
                          dry_run, stdin_data=sudo_password) == 0

# Generische DNF-Programme (24): alle userinstallierten Pakete mit
# Desktop-Datei, außer OS-Infrastruktur. Cache: 24 h.
DNF_APPS_CACHE = os.path.join(HOME, ".backup-suite-dnf-apps.json")
OS_DEFAULT_PKGS = {
    "plasma-desktop", "plasma-workspace", "plasma-print-manager", "plasma-drkonqi",
    "plasma-systemmonitor", "akonadi-server", "bluedevil", "colord-kde", "dolphin",
    "firewall-config", "gnome-disk-utility", "khelpcenter", "kcharselect",
    "kdebugsettings", "kdialog", "kfind", "kjournald", "kmenuedit", "konsole",
    "krdp", "krfb", "kwalletmanager5", "ksshaskpass", "polkit-kde", "pavucontrol-qt",
    "snapd-service", "coreutils", "system-config-language", "system-config-printer",
    "xfce4-panel", "xfce4-settings", "xfce4-terminal", "xfdesktop", "xfwm4",
    "zenity", "dnf-app-center", "nobara-automount", "nobara-driver-manager",
    "nobara-updater", "nobara-welcome", "flatpak", "flatpak-kcm",
    "java-25-openjdk-devel", "mediawriter", "ark", "okular", "kate", "spectacle",
    "filelight", "kdiskmark", "brave-browser", "librewolf", "mailcraft",
}

def _discover_dnf_apps():
    try:
        out = subprocess.run(["dnf", "repoquery", "--userinstalled", "--queryformat", "%{NAME}\n"],
                             capture_output=True, text=True, timeout=60).stdout
        userinstalled = {l.strip() for l in out.splitlines() if l.strip()}
        listing = subprocess.run(["rpm", "-qa", "-l", "--queryformat", "PKG:%{NAME}\n"],
                                 capture_output=True, text=True, timeout=120).stdout
    except Exception:
        return []
    file_to_pkg = {}
    current = None
    for line in listing.splitlines():
        if line.startswith("PKG:"):
            current = line[4:]
        elif line.startswith("/") and current:
            file_to_pkg[line] = current
    apps = []
    for d in ("/usr/share/applications", "/usr/local/share/applications"):
        if not os.path.isdir(d):
            continue
        for fn in sorted(os.listdir(d)):
            if not fn.endswith(".desktop"):
                continue
            try:
                txt = open(os.path.join(d, fn), encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            name = re.search(r"^Name=(.+)$", txt, re.M)
            exe = re.search(r"^Exec=([^\s%]+)", txt, re.M)
            if not (name and exe):
                continue
            binpath = exe.group(1)
            if not binpath.startswith("/"):
                binpath = "/usr/bin/" + binpath
            pkg = file_to_pkg.get(binpath)
            if pkg and pkg in userinstalled and pkg not in OS_DEFAULT_PKGS:
                apps.append({"pkg": pkg, "name": name.group(1), "desktop": fn})
    seen = {}
    for a in apps:
        seen.setdefault(a["pkg"], a)
    return sorted(seen.values(), key=lambda a: a["name"].lower())

def dnf_apps():
    try:
        data = json.load(open(DNF_APPS_CACHE, encoding="utf-8"))
        if datetime.now().timestamp() - data.get("ts", 0) < 86400:
            return data.get("apps", [])
    except Exception:
        pass
    apps = _discover_dnf_apps()
    try:
        json.dump({"ts": datetime.now().timestamp(), "apps": apps},
                  open(DNF_APPS_CACHE, "w", encoding="utf-8"))
    except Exception:
        pass
    return apps

def dnf_program_entry(app):
    pkg = app["pkg"]
    return {"key": f"dnf-{pkg}", "name": app["name"], "icon": "📦",
            "install_type": "dnf", "root": True, "dnf_pkg": pkg,
            "desc": f"RPM-Paket ({pkg})",
            "data": f"Einstellungen (~/.config/{pkg})",
            "was": f"{app['name']} als RPM-Paket.",
            "macht": "Wird frisch per dnf installiert; die Daten-Wiederherstellung stellt die Einstellungen (~/.config) wieder her.",
            "beinhaltet": "Deine Einstellungen aus der Nextcloud-Config-Kopie.",
            "status": (lambda pkg=pkg: "installiert" if _cmd_ok(["rpm", "-q", pkg]) else "FEHLT")}

# AppImages als einzelne Programme (14d): je Programm GitHub-Repo + Beschreibung.
# repo: owner/name für die GitHub-Releases-API; None = Download-Link manuell (Unsloth).
# match: Dateinamen-Muster in ~/AppImages (Status + Daten-Restore).
APPIMAGE_PROGRAMS = [
    {"key": "appimage-amethyst", "name": "Amethyst Mod Manager", "icon": "🎮",
     "repo": "ChrisDKN/Amethyst-Mod-Manager", "match": "amethyst",
     "desc": "Linux-nativer Mod-Manager für diverse Spiele (GitHub: „A Linux native mod manager for a variety of games“)",
     "was": "Ein Linux-nativer Mod-Manager für diverse Spiele, mit Unterstützung für Nexus Mods (nxm://-Links), Thunderstore und Wabbajack.",
     "macht": "Verwaltet Mods, Profile und die Installation in die Spiele; frisch installieren lädt die neueste AppImage von GitHub.",
     "beinhaltet": "Die AppImage-Datei selbst; die Spiel-Daten (Profile, Mods) liegen unter Amethyst → Games."},
    {"key": "appimage-goverlay", "name": "Goverlay", "icon": "🎛️",
     "repo": "benjamimgois/goverlay", "match": "goverlay",
     "desc": "Einfache Oberfläche zum Einstellen von Linux-Spiele-Tools (GitHub: „easy graphical interface to configure linux gaming applications“)",
     "was": "Eine einfache grafische Oberfläche, mit der du Spiele-Tools wie MangoHud oder lsfg-vk einstellen kannst.",
     "macht": "Öffnet eine übersichtliche Einstellungsseite für deine Spiele-Overlays; frisch installieren lädt die neueste AppImage von GitHub.",
     "beinhaltet": "Die AppImage-Datei selbst."},
    {"key": "appimage-liquidframes", "name": "LiquidFrames", "icon": "⚡",
     "repo": "Syluxium-Industries/LiquidFrames", "match": "liquidframes",
     "desc": "Frame-Generation und Upscaling für Linux (GitHub: „Linux frame generation and upscaling application powered by the Syluxium Motion engine“)",
     "was": "Ein Programm, das zwischen echten Spielbildern zusätzliche Bilder erzeugt und die Auflösung verbessert — für flüssigere Spiele.",
     "macht": "Erzeugt zusätzliche Bilder (Frame Generation) und skaliert die Auflösung hoch; frisch installieren lädt die neueste AppImage von GitHub.",
     "beinhaltet": "Die AppImage-Datei selbst; die Einstellungen liegen in der AppImage-Config."},
    {"key": "appimage-pince", "name": "Pince", "icon": "🔍",
     "repo": "korcankaraokcu/PINCE", "match": "pince",
     "desc": "Reverse-Engineering-Werkzeug für Linux (GitHub: „Reverse engineering tool for Linux“ — GDB-Frontend, Fokus Spiele)",
     "was": "Ein Werkzeug zum Untersuchen von Programmen und Spielen (Reverse Engineering), als grafische Oberfläche über GDB.",
     "macht": "Hilft dir, Programme und Spiele von innen zu verstehen und zu verändern; frisch installieren lädt die neueste AppImage von GitHub.",
     "beinhaltet": "Die AppImage-Datei selbst."},
    {"key": "appimage-unsloth", "name": "Unsloth", "icon": "🧠",
     "repo": None, "match": "unsloth",
     "desc": "Lokale KI-Oberfläche zum Ausführen und Trainieren von Modellen (Download: unsloth.ai)",
     "was": "Eine lokale KI-Oberfläche, mit der du Sprachmodelle auf deinem PC ausführen und trainieren kannst.",
     "macht": "Lädt und betreibt deine KI-Modelle (inkl. dem Embedding-Modell für Hermes); der Download erfolgt über unsloth.ai.",
     "beinhaltet": "Die AppImage-Datei selbst; die Modelle werden in Unsloth verwaltet."},
]
APPIMAGE_BY_KEY = {p["key"]: p for p in APPIMAGE_PROGRAMS}

# Hermes-Plugins/Skills (unter Hermes eingeordnet, kein eigenständiges Programm)
HERMES_PLUGINS = {
    "camofox": {"name": "Camofox (Plugin)"},
}


def _appimage_file(match, base=None):
    """Dateiname in base (Standard: ~/AppImages) per Muster finden."""
    base = base or os.path.join(HOME, "AppImages")
    try:
        for f in sorted(os.listdir(base)):
            if f.lower().startswith(match.lower()) and f.lower().endswith(".appimage"):
                return f
    except OSError:
        return None
    return None


def _prog_appimage_status(match):
    f = _appimage_file(match)
    return f"vorhanden ({f})" if f else "FEHLT"
PROGRAM_GROUPS = [
    ("flatpak", "📦 Flatpak", "Per Flatpak aus dem Internet installieren"),
    ("snap", "📦 Snap", "Per Snap aus dem Internet installieren"),
    ("dnf", "📦 RPM / DNF", "System-Pakete — Installation braucht Root (Passwort)"),
    ("appimage", "📦 AppImage", "Tragbare Dateien — neueste Version von GitHub, Daten aus der Nextcloud-Kopie"),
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
         "was": "Das Langzeitgedächtnis von Hermes — die Erinnerungsdatenbank, in der Hermes alles abspeichert, was er über dich und deine Projekte weiß.",
         "macht": "Wird zurückkopiert, damit Hermes sich wieder erinnert und deine Projekte kennt.",
         "beinhaltet": "DB-Daten (Erinnerungen, Gesprächsverlauf, Aufzeichnungen, Profile), Gateway-Config und Code-Patches, interne Hermes-Erinnerung (MEMORY.md / USER.md).",
         "paths": ["tencentdb/", "memories/"], "catalog": "tencentdb"},
        {"icon": "💬", "title": "Sessions", "desc": "Gesprächsverlauf nach Projekt",
         "was": "Alle bisherigen Gespräche mit Hermes, sortiert nach Projekt.",
         "macht": "Stellt einzelne Gespräche oder ganze Projekte wieder her, damit du an einer alten Unterhaltung weitermachen kannst.",
         "beinhaltet": "Alle Chat-Verläufe mit Titel, Datum und Nachrichtenanzahl.",
         "paths": ["sessions/"], "catalog": "sessions"},
        {"icon": "📚", "title": "Skills", "desc": "Fähigkeiten & Anleitungen nach Kategorie",
         "was": "Die Fähigkeiten von Hermes — Anleitungen, die ihm zeigen, wie er bestimmte Aufgaben erledigt (z. B. Recherche, Home Assistant).",
         "macht": "Stellt einzelne Fähigkeiten oder ganze Kategorien wieder her.",
         "beinhaltet": "Alle Skill-Beschreibungen, sortiert nach Kategorie (Recherche, Home Assistant, …).",
         "paths": ["skills/"], "catalog": "skills"},
        {"icon": "🔌", "title": "Plugins", "desc": "Erweiterungen",
         "was": "Erweiterungen, die Hermes zusätzliche Funktionen geben (z. B. Statusleiste, Desktop-Plugins).",
         "macht": "Stellt einzelne Plugins wieder her.",
         "beinhaltet": "Alle installierten Plugins mit Namen und Beschreibung.",
         "paths": ["plugins/"], "catalog": "plugins"},
        {"icon": "⏰", "title": "Geplante Aufgaben", "desc": "Cronjobs",
         "was": "Wiederkehrende Aufgaben, die Hermes automatisch ausführt (z. B. täglicher Update-Check).",
         "macht": "Stellt geplante Aufgaben wieder her, damit sie weiter automatisch laufen.",
         "beinhaltet": "Alle Cronjobs mit Name, Zeitplan und Beschreibung.",
         "paths": ["cron/"], "catalog": "cron"},
        {"icon": "⚙️", "title": "Systemdaten", "desc": "Datenbanken, Cache & Protokolle",
         "was": "Die Kern-Datenbank von Hermes mit allen Einstellungen und dem Gesamtzustand.",
         "macht": "Stellt die Gesamtdatenbank wieder her — das Herzstück von Hermes.",
         "beinhaltet": "state.db, kanban.db, projects.db, auth.lock, Cache, Protokolle und Sicherungskopien.",
         "paths": ["state.db", "kanban.db", "projects.db", "auth.lock",
                   "cache/", "logs/", ".curator_backups/"], "catalog": "systemdaten"},
    ],
    "webui": [
        {"icon": "🌐", "title": "WebUI", "desc": "Quellcode + Config",
         "was": "Die Web-Oberfläche, über die du Hermes im Browser nutzt.",
         "macht": "Stellt Quellcode und Einstellungen der WebUI wieder her.",
         "beinhaltet": "hermes-webui Quellcode, Config und Start-Skripte.",
         "paths": ["hermes-webui/"], "expand": "hermes-webui/"},
    ],
    "system": [
        {"icon": "🧠", "title": "Hermes", "desc": "Alles Hermes-Eigene: Skripte, Dienste, Gateway, Patches, Geheimnisse",
         "was": "Alles, was zu Hermes gehört und von Hermes erstellt wurde — Skripte, Dienste, Gateway, Patches und Geheimnisse.",
         "macht": "Stellt die Hermes-Systemteile wieder her (Dienste, Skripte, Gateway-Config).",
         "beinhaltet": "Systemd-Units, Skripte, lokale Binärdateien, MemoryCore-Patches, tdai-gateway.yaml und hermes.env.",
         "paths": ["systemd-user/", "scripts/", "local-bin/", "memorycore-local/",
                   "tdai-gateway.yaml", "secrets/"], "catalog": "hermes"},
        {"icon": "⚙️", "title": "PC-Dienste & Skripte", "desc": "Nobara-System: Startprogramme & eigene Skripte (ohne Hermes)",
         "was": "Startprogramme und eigene Skripte des PCs — ohne Hermes.",
         "macht": "Stellt PC-Dienste und Skripte wieder her.",
         "beinhaltet": "Systemd-Units, Skripte und lokale Binärdateien des PCs (ohne Hermes).",
         "paths": ["systemd-user/", "scripts/", "local-bin/"], "catalog": "dienste"},
        {"icon": "🔑", "title": "Zugangsdaten", "desc": "SSH-Schlüssel — ohne diese kein GitHub-Zugang",
         "was": "Deine SSH-Schlüssel — der digitale Schlüssel für GitHub und andere Dienste.",
         "macht": "Stellt die SSH-Schlüssel wieder her, damit du dich wieder anmelden kannst.",
         "beinhaltet": "id_ed25519, known_hosts und weitere Schlüssel.",
         "paths": ["ssh/"], "catalog": "zugang"},
        {"icon": "🖥️", "title": "Desktop & Config", "desc": "Startmenü-Einträge, KDE-Einstellungen & App-Configs",
         "was": "Deine Desktop-Einstellungen: Startmenü-Einträge, KDE-Oberfläche und App-Configs.",
         "macht": "Stellt dein Aussehen und deine Einstellungen wieder her.",
         "beinhaltet": "Startmenü-Einträge, KDE-Einstellungen, Nextcloud-Client-Config und App-Configs.",
         "paths": ["kde/", "nextcloud-client/", "configs/", "applications/"], "catalog": "desktop"},
        {"icon": "📋", "title": "Installierte Programme (Listen)", "desc": "Alle installierten Flatpaks & System-Pakete — einzeln nachinstallieren",
         "was": "Listen aller installierten Programme (Flatpaks und System-Pakete) mit Versionen.",
         "macht": "Du kannst einzelne Programme aus der Liste frisch nachinstallieren.",
         "beinhaltet": "flatpak-list.txt und dnf-userinstalled.txt.",
         "paths": ["flatpak-list.txt", "dnf-userinstalled.txt"], "catalog": "listen"},
        {"icon": "🌐", "title": "Browser", "desc": "Firefox-Profile & Schlüsseldateien",
         "was": "Deine Firefox-Profile mit Lesezeichen, Verlauf und gespeicherten Schlüsseln.",
         "macht": "Stellt deine Browser-Einstellungen wieder her.",
         "beinhaltet": "Firefox-Profile und Schlüsseldateien.",
         "paths": ["browser/"], "catalog": "browser"},
        {"icon": "📝", "title": "Obsidian", "desc": "App-Einstellungen & Addons",
         "was": "Die Einstellungen und Addons der Obsidian-App (die Notizen selbst liegen im Vault).",
         "macht": "Stellt die Obsidian-App-Einstellungen wieder her.",
         "beinhaltet": "App-Einstellungen und Addons von Obsidian.",
         "paths": ["obsidian/"], "catalog": "obsidian"},
    ],
}


def scan_zips(kind):
    rx = ZIP_RES[kind]
    items = []
    try:
        for name in os.listdir(BACKUP_DIR):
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
    # Nach Änderungszeit sortieren, nicht nach Dateiname: Namen sind
    # DD.MM.YYYY_HH:MM — lexikographisch steht 31.12.2026 über 02.01.2027.
    items.sort(key=lambda it: it["mtime"], reverse=True)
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


def run_cmd_stream(cmd, dry_run=False, stdin_data=None, env=None):
    if dry_run:
        job_note(f"DRY-RUN: würde ausführen: {' '.join(cmd)}")
        return 0
    job_note("» " + " ".join(cmd))
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE if stdin_data else None,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1, env=env)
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


CONFIG_JSON_FILE = os.path.join(HOME, ".backup-suite-config.json")
CONFIG_TXT_FILE = os.path.join(HOME, ".backup-suite-config.txt")


def load_suite_config():
    """Backup-Einstellungen je Eintrag: {key: {hour, active, note}}."""
    try:
        with open(CONFIG_JSON_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_suite_config(key, hour, active, note):
    """Schreibt JSON (Anzeige) + TXT (key|stunde|aktiv) für das Sync-Skript."""
    cfg = load_suite_config()
    cfg[key] = {"hour": hour, "active": bool(active), "note": note}
    with open(CONFIG_JSON_FILE, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2, ensure_ascii=False)
    lines = []
    for k in sorted(cfg):
        entry = cfg[k]
        lines.append(f"{k}|{entry.get('hour', '')}|{1 if entry.get('active', True) else 0}")
    with open(CONFIG_TXT_FILE, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + ("\n" if lines else ""))


# Programm -> Backup-Quelle: ("sync", "key1,key2") oder ("script", pfad, label)
_BACKUP_SCRIPT = os.path.join(HOME, "hermes-auto-backup.sh")
PROGRAM_BACKUP = {
    "hermes": ("script", _BACKUP_SCRIPT, "Hermes-Backup"),
    "amethyst": ("sync", "amethyst-config,amethyst-share,amethyst-flatpak,games", "Amethyst"),
    "appimage-amethyst": ("sync", "amethyst-config,amethyst-share,amethyst-flatpak,games", "Amethyst"),
    "prism": ("sync", "prism-launcher", "Prism Launcher"),
    "obsidian": ("sync", "obsidian-vault", "Obsidian-Vault"),
    "appimage-goverlay": ("sync", "appimages", "AppImages"),
    "appimage-liquidframes": ("sync", "appimages", "AppImages"),
    "appimage-pince": ("sync", "appimages", "AppImages"),
    "appimage-unsloth": ("sync", "appimages", "AppImages"),
    "ktquant": ("script", _BACKUP_SCRIPT, "System-Backup (ktquant-Skripte)"),
    "corespread": ("script", _BACKUP_SCRIPT, "System-Backup (Skripte)"),
    "chatterbox": ("script", _BACKUP_SCRIPT, "System-Backup (Skripte)"),
    "esphome": ("script", _BACKUP_SCRIPT, "System-Backup (Skripte)"),
    "camofox": ("script", _BACKUP_SCRIPT, "System-Backup (Skripte)"),
    "brave": ("script", _BACKUP_SCRIPT, "System-Backup (Browser-Profil)"),
    "librewolf": ("sync", "config", "LibreWolf-Profil"),
    "mailcraft": ("sync", "mailcraft-files,mailcraft-share", "Mailcraft"),
}


def backup_now(dry_run, kind, value):
    """Backup jetzt erstellen: nur die Sync-Ziele (SYNC_ONLY) oder das
    Backup-Skript. Manuell = explizit, Config (Stunde/An-Aus) wird ignoriert."""
    if kind == "sync":
        job_note(f"Backup erstellen: SYNC_ONLY={value} werkbank-nextcloud-sync.sh")
        if dry_run:
            job_note("DRY-RUN: würde nur diese Sync-Ziele sichern")
            return True
        env = dict(os.environ, SYNC_ONLY=value)
        return run_cmd_stream(["/bin/bash", os.path.join(HOME, "werkbank-nextcloud-sync.sh")],
                              dry_run, env=env) == 0
    job_note(f"Backup erstellen: {value}")
    if dry_run:
        job_note("DRY-RUN: würde das Backup-Skript ausführen")
        return True
    return run_cmd_stream(["/bin/bash", value], dry_run) == 0


def entry_params(key):
    """Parameter eines Eintrags fürs Edit-Panel (Programm oder Sync-Ziel)."""
    cfg = load_suite_config().get(key, {})
    base = {"key": key, "hour": cfg.get("hour", ""), "active": cfg.get("active", True),
            "note": cfg.get("note", "")}
    if key in TARGET_BY_KEY:
        t = TARGET_BY_KEY[key]
        return {**base, "name": t["name"], "kind": "Ordner",
                "install_type": "Sync-Ziel (Nextcloud)",
                "data_path": t["dst"], "backup_dest": t["src"],
                "schedule": "Stündlich mit Änderungsprüfung"}
    kind, value = classify_key(key)
    if kind == "program":
        p = PROGRAM_BY_KEY[key]
        return {**base, "name": p["name"], "kind": "Programm",
                "install_type": p.get("install_type", "andere"),
                "data_path": p.get("data", "—"),
                "backup_dest": "Nextcloud-Sync / System-Backup",
                "schedule": "Stündlich mit Änderungsprüfung"}
    if kind == "appimage":
        p = APPIMAGE_BY_KEY[key]
        return {**base, "name": p["name"], "kind": "Programm",
                "install_type": "appimage", "data_path": os.path.join(HOME, "AppImages"),
                "backup_dest": os.path.join(NC_BACKUP, "appimages"),
                "schedule": "Stündlich mit Änderungsprüfung"}
    if kind == "plugin":
        return {**base, "name": HERMES_PLUGINS[key]["name"], "kind": "Hermes-Plugin",
                "install_type": "hermes-plugin", "data_path": os.path.join(HOME, ".hermes"),
                "backup_dest": "Hermes-Backup (ZIP)",
                "schedule": "Stündlich mit Änderungsprüfung"}
    if kind == "flatpak":
        fid = value
        name = next((a["name"] for a in installed_flatpaks() if a["id"] == fid), fid)
        return {**base, "name": name, "kind": "Programm", "install_type": "flatpak",
                "data_path": os.path.join(HOME, ".var", "app", fid),
                "backup_dest": os.path.join(NC_BACKUP, "flatpak-data", fid),
                "schedule": "Stündlich mit Änderungsprüfung"}
    if kind == "dnf":
        pkg = value
        name = next((a["name"] for a in dnf_apps() if a["pkg"] == pkg), pkg)
        return {**base, "name": name, "kind": "Programm", "install_type": "dnf",
                "data_path": os.path.join(HOME, ".config", pkg),
                "backup_dest": os.path.join(NC_BACKUP, "config", pkg),
                "schedule": "Stündlich mit Änderungsprüfung"}
    return None


# ---------- Job-Monitor (21): automatische Backups ----------

JOB_MONITOR = [
    {"key": "hermes-backup", "name": "Hermes-Backup", "script": "hermes-auto-backup.sh",
     "service": "hermes-backup.service", "timer": "hermes-backup.timer",
     "desc": "Hermes + System-ZIPs, stündlich (nur bei Änderungen)"},
    {"key": "werkbank-nextcloud-sync", "name": "Nextcloud-Sync", "script": "werkbank-nextcloud-sync.sh",
     "service": "werkbank-nextcloud-sync.service", "timer": "werkbank-nextcloud-sync.timer",
     "desc": "Ordner → Nextcloud, stündlich (nur bei Änderungen)"},
    {"key": "hermes-zip-mirror", "name": "Zweitkopie (2. Platte)", "script": "hermes-zip-mirror.sh",
     "service": "hermes-zip-mirror.service", "timer": "hermes-zip-mirror.timer",
     "desc": "ZIPs auf die zweite Platte, stündlich (nur bei neuen ZIPs)"},
    {"key": "kicoding-nextcloud-sync", "name": "Kicoding-Sync", "script": "kicoding-nextcloud-sync.sh",
     "service": "kicoding-nextcloud-sync.service", "timer": "kicoding-nextcloud-sync.timer",
     "desc": "ICM-Projekte → Nextcloud/Backup suite/kicoding, stündlich (nur bei Änderungen)"},
]

def _sysctl_show(unit, props):
    try:
        out = subprocess.run(["systemctl", "--user", "show", unit, "-p", ",".join(props)],
                             capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return {}
    res = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            res[k] = v
    return res

def _fmt_sysd_time(s):
    m = re.search(r"(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2})", s or "")
    if not m:
        return "—"
    return f"{m.group(3)}.{m.group(2)}. {m.group(4)}:{m.group(5)}"

def _unit_detail(unit):
    """Liest OnCalendar/Persistent/ExecStart/Type/Description aus einer Unit-Datei."""
    path = os.path.expanduser(f"~/.config/systemd/user/{unit}")
    detail = {}
    if os.path.isfile(path):
        for line in open(path, encoding="utf-8", errors="replace"):
            line = line.strip()
            if "=" in line and not line.startswith(("#", ";", "[")):
                k, v = line.split("=", 1)
                if k in ("OnCalendar", "Persistent", "ExecStart", "Type", "Description", "RandomizedDelaySec"):
                    detail[k] = v
    return detail

def _parse_oncalendar(expr):
    """OnCalendar-Ausdruck in Formular-Felder zerlegen (best effort)."""
    cfg = {"freq": "daily", "interval": 1, "start": "00:00", "days": [],
           "persistent": True, "raw": expr}
    if expr == "hourly":
        cfg.update(freq="hourly", start="00:00")
        return cfg
    m2 = re.match(r"^(?:([A-Za-z,]+)\s+)?\*\-\*-\*\s+(\*/\d+|\*|\d\d):(\d\d):(\d\d)$", expr)
    if m2:
        days_s, hour_s, minute, _sec = m2.groups()
        if days_s:
            cfg["days"] = [d.strip() for d in days_s.split(",") if d.strip()]
            cfg.update(freq="weekly", start=f"{hour_s}:{minute}")
        elif hour_s.startswith("*/"):
            cfg.update(freq="interval", interval=int(hour_s[2:]), start=f"00:{minute}")
        elif hour_s == "*":
            cfg.update(freq="hourly", start=f"00:{minute}")
        else:
            cfg.update(freq="daily", start=f"{hour_s}:{minute}")
        return cfg
    return cfg

def _build_oncalendar(cfg):
    freq = cfg.get("freq", "daily")
    start = cfg.get("start", "00:00") or "00:00"
    hh, mm = (start.split(":") + ["00"])[:2]
    hh, mm = hh.zfill(2), mm.zfill(2)
    if freq == "hourly":
        return f"*-*-* *:{mm}:00"
    if freq == "interval":
        n = max(1, min(23, int(cfg.get("interval", 1) or 1)))
        return f"*-*-* */{n}:{mm}:00"
    if freq == "weekly":
        days = [d for d in cfg.get("days", []) if d in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")]
        if not days:
            raise ValueError("Für wöchentlich mindestens einen Tag wählen.")
        return f"{','.join(days)} *-*-* {hh}:{mm}:00"
    return f"*-*-* {hh}:{mm}:00"

def _human_schedule(cfg):
    freq = cfg.get("freq", "daily")
    if freq == "hourly":
        return f"Stündlich (ab {cfg.get('start', '00:00')})"
    if freq == "interval":
        return f"Alle {cfg.get('interval', 1)} Stunden (ab {cfg.get('start', '00:00')})"
    if freq == "weekly":
        days = {"Mon": "Mo", "Tue": "Di", "Wed": "Mi", "Thu": "Do",
                "Fri": "Fr", "Sat": "Sa", "Sun": "So"}
        return f"Wöchentlich {', '.join(days.get(d, d) for d in cfg.get('days', []))} um {cfg.get('start', '00:00')}"
    return f"Täglich um {cfg.get('start', '00:00')}"

def read_timer(key):
    entry = next((j for j in JOB_MONITOR if j["key"] == key), None)
    if not entry:
        return None
    td = _unit_detail(entry["timer"])
    cfg = _parse_oncalendar(td.get("OnCalendar", "hourly"))
    cfg.update(key=key, name=entry["name"], timer_unit=entry["timer"],
               service_unit=entry["service"],
               persistent=td.get("Persistent", "false") == "true")
    cfg["human"] = _human_schedule(cfg)
    return cfg

def save_timer(key, cfg):
    entry = next((j for j in JOB_MONITOR if j["key"] == key), None)
    if not entry:
        return False, "Unbekannter Job"
    try:
        expr = _build_oncalendar(cfg)
    except (ValueError, KeyError) as e:
        return False, str(e)
    try:
        r = subprocess.run(["systemd-analyze", "calendar", expr],
                           capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            return False, "Ungültiger Zeitplan: " + ((r.stderr or r.stdout).strip().splitlines() or ["?"])[0]
    except Exception as e:
        return False, f"Validierung fehlgeschlagen: {e}"
    path = os.path.expanduser(f"~/.config/systemd/user/{entry['timer']}")
    try:
        if os.path.isfile(path):
            bak = path + ".bak-" + datetime.now().strftime("%Y%m%d-%H%M%S")
            shutil.copy2(path, bak)
        desc = _unit_detail(entry["timer"]).get("Description") or entry["name"]
        content = (f"[Unit]\nDescription={desc}\n\n"
                   f"[Timer]\nOnCalendar={expr}\n"
                   f"Persistent={'true' if cfg.get('persistent', True) else 'false'}\n\n"
                   f"[Install]\nWantedBy=timers.target\n")
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        # Repo-Kopie synchron halten (install.sh nutzt sie auf einem frischen PC)
        repo_copy = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "systemd", entry["timer"])
        if os.path.isfile(repo_copy):
            with open(repo_copy, "w", encoding="utf-8") as f:
                f.write(content)
        else:
            job_note(f"Repo-Kopie fehlt: {repo_copy} — Timer-Änderung nur lokal")
        r = subprocess.run(["systemctl", "--user", "daemon-reload"], timeout=30)
        if r.returncode != 0:
            return False, "daemon-reload fehlgeschlagen"
        subprocess.run(["systemctl", "--user", "restart", entry["timer"]], timeout=30)
        # Restart-Rückgabe wird über ActiveState geprüft (unten).
        st = _sysctl_show(entry["timer"], ["ActiveState", "NextElapseUSecRealtime"])
        if st.get("ActiveState") != "active":
            # Unit ist geschrieben und der Timer neu gestartet (30) —
            # kein Fehler melden, sondern als Warnung durchreichen.
            return True, ("Gespeichert (Unit geschrieben, Timer neu gestartet), "
                          "aber Timer ist nicht aktiv — prüfe systemctl --user status "
                          + entry["timer"])
        return True, f"Gespeichert. Nächster Lauf: {_fmt_sysd_time(st.get('NextElapseUSecRealtime', ''))}"
    except OSError as e:
        return False, str(e)

def job_monitor_status():
    jobs = []
    for j in JOB_MONITOR:
        svc = _sysctl_show(j["service"], ["ActiveState", "ExecMainStartTimestamp",
                                          "ExecMainExitTimestamp", "ExecMainStatus"])
        tim = _sysctl_show(j["timer"], ["NextElapseUSecRealtime", "ActiveState"])
        running = svc.get("ActiveState") == "active"
        start, end = svc.get("ExecMainStartTimestamp", ""), svc.get("ExecMainExitTimestamp", "")
        duration = None
        try:
            if start and end:
                duration = int((datetime.strptime(end[:23], "%a %Y-%m-%d %H:%M:%S")
                                - datetime.strptime(start[:23], "%a %Y-%m-%d %H:%M:%S")).total_seconds())
        except Exception:
            pass
        status = "läuft" if running else ("Fehler" if svc.get("ExecMainStatus") not in (None, "", "0") else "ok")
        td = _unit_detail(j["timer"])
        sd = _unit_detail(j["service"])
        info = {"key": j["key"], "name": j["name"], "script": j["script"],
                "desc": j["desc"], "status": status, "running": running,
                "last": _fmt_sysd_time(start), "duration_s": duration,
                "next": _fmt_sysd_time(tim.get("NextElapseUSecRealtime", "")),
                "timer_active": tim.get("ActiveState") == "active", "skipped": False,
                "schedule": {"timer_unit": j["timer"], "oncalendar": td.get("OnCalendar", "—"),
                             "human": _human_schedule(_parse_oncalendar(td.get("OnCalendar", ""))),
                             "persistent": td.get("Persistent", "false") == "true",
                             "randomized_delay": td.get("RandomizedDelaySec", ""),
                             "service_unit": j["service"], "type": sd.get("Type", "—"),
                             "exec_start": sd.get("ExecStart", "—"),
                             "description": td.get("Description", "") or sd.get("Description", "")}}
        if j["key"] == "hermes-backup" and os.path.isfile(STATUS_FILE):
            try:
                st = json.load(open(STATUS_FILE, encoding="utf-8"))
                info["skipped"] = bool(st.get("skipped"))
                if st.get("duration_seconds") is not None:
                    info["duration_s"] = st["duration_seconds"]
                if st.get("completed_at"):
                    info["last"] = str(st["completed_at"])[:16].replace("T", " ")
                if st.get("status") == "error":
                    info["status"] = "Fehler"
            except Exception:
                pass
        jobs.append(info)
    return jobs

SCRIPT_WHITELIST = {j["key"]: os.path.join(HOME, j["script"]) for j in JOB_MONITOR}

def read_script(key):
    path = SCRIPT_WHITELIST.get(key)
    if not path or not os.path.isfile(path):
        return None
    return {"key": key, "name": os.path.basename(path), "path": path,
            "content": open(path, encoding="utf-8", errors="replace").read()}

def save_script(key, content):
    path = SCRIPT_WHITELIST.get(key)
    if not path:
        return False, "Unbekanntes Skript"
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
        r = subprocess.run(["bash", "-n", tmp], capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            os.unlink(tmp)
            return False, "Syntax-Fehler: " + ((r.stderr.strip().splitlines() or ["?"])[0])
        bak = path + ".bak-" + datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copy2(path, bak)
        os.replace(tmp, path)
        os.chmod(path, 0o755)
        return True, "Sicherung: " + os.path.basename(bak)
    except OSError as e:
        return False, str(e)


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
                        "flatpak install -y io.github.Amethyst.ModManager  — oder AppImage aus Nextcloud/Backup suite/appimages/ nach ~/AppImages/ kopieren", True),
    "amethyst-share": ("Amethyst (Mod-Manager)", _amethyst_installed,
                       "flatpak install -y io.github.Amethyst.ModManager  — oder AppImage aus Nextcloud/Backup suite/appimages/ nach ~/AppImages/ kopieren", True),
    "amethyst-flatpak": ("Amethyst (Mod-Manager)", _amethyst_installed,
                         "flatpak install -y io.github.Amethyst.ModManager", True),
    "games": ("Amethyst (Mod-Manager)", _amethyst_installed,
              "flatpak install -y io.github.Amethyst.ModManager  — oder AppImage aus Nextcloud/Backup suite/appimages/ nach ~/AppImages/ kopieren", True),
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
        job_note(f"  FEHLER: Quelle fehlt ({t['src']}) — nichts wiederhergestellt")
        return False
    if not dry_run:
        os.makedirs(t["dst"], exist_ok=True)
    return run_cmd_stream(["rsync", "-a", "--progress", *t["flags"],
                           t["src"] + "/", t["dst"] + "/"], dry_run) == 0


def restore_flatpak_app(app, dry_run=False):
    """Einzelne Flatpak-App nach Prüfung wiederherstellen (Verdikt-Logik)."""
    app_dir = os.path.join(NC_BACKUP, "flatpak-data", app)
    if not os.path.isdir(app_dir):
        job_note(f"  übersprungen: {app} (Backup fehlt)")
        return "skip"
    count = file_count(app_dir)
    if not count:
        job_note(f"  skip: {app} (Backup leer)")
        return "skip"
    try:
        installed = set(subprocess.run(
            ["flatpak", "list", "--app", "--columns=application"],
            capture_output=True, text=True, timeout=30).stdout.split())
    except Exception:
        installed = None
    if installed is not None and app not in installed:
        # Vorbedingung (30): App muss erst installiert werden
        # (restore_program installiert + stellt Daten wieder her).
        # Übersprung wird geloggt und in der Zusammenfassung
        # von restore_flatpak_data ausgewiesen — kein Fehler.
        job_note(f"  skip: {app} (Flatpak nicht installiert) — erst installieren")
        return "skip"
    local = os.path.join(HOME, ".var", "app", app)
    if os.path.isdir(local) and os.listdir(local):
        job_note(f"  WARNUNG: {app} — lokale Daten vorhanden, nicht überschrieben")
        return "skip"
    job_note(f"  restore: {app}")
    return run_cmd_stream(["rsync", "-a", "--progress", app_dir + "/", local + "/"],
                          dry_run) == 0


def restore_flatpak_data(dry_run=False):
    src = os.path.join(NC_BACKUP, "flatpak-data")
    if not os.path.isdir(src):
        # Daten fehlen (nicht nur eine Vorbedingung): kein Erfolg melden.
        job_note("  FEHLER: Flatpak-Kopie fehlt — nichts wiederhergestellt")
        return False
    ok = True
    apps = sorted(d for d in os.listdir(src) if os.path.isdir(os.path.join(src, d)))
    restored = skips = 0
    for app in apps:
        r = restore_flatpak_app(app, dry_run)
        if r is False:
            ok = False
        elif r == "skip":
            skips += 1
        else:
            restored += 1
    if apps:
        job_note(f"  Flatpak-Daten: {len(apps)} Apps geprüft, "
                 f"{restored} wiederhergestellt, {skips} übersprungen "
                 f"(Übersprünge im Log — nicht installiert / lokale Daten vorhanden)")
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
            if not safe_rel(sub):
                job_note(f"  übersprungen: ungültiger Pfad {sub!r}")
                ok = False
                continue
            if restore_flatpak_app(sub, dry_run) is False:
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
            if os.path.lexists(src):
                # Socket/FIFO o. ä. (z. B. laufender Amethyst-Socket):
                # keine Datei/Ordner — Skip, kein Fehler.
                job_note(f"  übersprungen: {sub} (Sonderdatei, kein Restore)")
                continue
            job_note(f"  FEHLER: Quelle fehlt ({sub}) — nichts wiederhergestellt")
            ok = False
            continue
        job_note(f"  {sub}")
        if not dry_run:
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
    if rel == "configs":
        return os.path.join(HOME, ".config")
    if rel == "secrets":
        return os.path.join(HOME, ".hermes")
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
        if rel == prefix.rstrip("/") or rel.startswith(prefix):
            if prefix == "memorycore-local/" and not os.path.isdir(MEMORYCORE_DIR):
                return None
            return os.path.join(base, rel[len(prefix):]) if rel.startswith(prefix) else base
    if rel == "browser":
        return os.path.join(HOME, ".mozilla", "firefox")
    if rel == "browser/brave":
        return os.path.join(HOME, ".config", "BraveSoftware")
    if rel.startswith("browser/brave/"):
        return os.path.join(HOME, ".config", "BraveSoftware", rel[len("browser/brave/"):])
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
        # Verteidigung in Tiefe: unsichere Pfade hier nie übernehmen.
        if not safe_rel(rel.rstrip("/")):
            job_note(f"  übersprungen: {rel} (unsicherer Pfad)")
            ok = False
            continue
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
        ssh_dir = os.path.join(HOME, ".ssh")
        if os.path.isdir(ssh_dir):
            for name in os.listdir(ssh_dir):
                p = os.path.join(ssh_dir, name)
                if os.path.isfile(p) and not name.endswith(".pub"):
                    try:
                        os.chmod(p, 0o600)
                    except OSError:
                        pass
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
        # Zip-Slip-Schutz: Einträge mit ".." / absolutem Pfad nie übernehmen.
        if not safe_rel(rel.rstrip("/")):
            job_note(f"  übersprungen: {rel} (unsicherer Pfad)")
            continue
        if rel in valid:
            checked.append(rel)
        elif rel.endswith("/") and any(e.startswith(rel) for e in valid):
            checked.append(rel)
        else:
            job_note(f"  übersprungen: {rel} (nicht im ZIP)")
    if not checked:
        job_note("  Keine gültigen Einträge ausgewählt")
        return False
    # Sicherung vor jedem Restore, der in ~/.hermes schreibt (Prinzip 5).
    if kind in ("hermes", "system"):
        safety_snapshot(dry_run)
    stage = tempfile.mkdtemp(prefix="backup-suite-restore-")
    try:
        if run_cmd_stream(["unzip", "-o", path, "-d", stage, *checked],
                          dry_run) != 0:
            return False
        ok = copy_selected(stage, kind, checked, dry_run)
        if ok and kind == "hermes" and not dry_run and "config.yaml" in checked:
            # config.yaml ersetzt: Gateway neu starten, damit die neue
            # Config greift (30) — sonst läuft der Gateway mit alter
            # Config weiter.
            job_note("config.yaml wiederhergestellt — tdai-Gateway neu starten")
            run_cmd_stream(["systemctl", "--user", "restart", "tdai-gateway.service"],
                           dry_run)
        return ok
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
        job_note("  FEHLER: Hermes-Binary nicht gefunden — Schritt nicht ausgeführt (Suite läuft ohne Hermes, aber der Restore ist damit unvollständig).")
        return False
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
            job_note(f"  FEHLER: {kind}: keine Version vorhanden — nicht wiederhergestellt")
            ok = False
    items = scan_zips("hermes")
    if items:
        if not restore_hermes_backup(items[0]["path"], dry_run):
            ok = False
    else:
        job_note("  FEHLER: Hermes-Backup: keine Version vorhanden — nicht wiederhergestellt")
        ok = False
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
        # Ehrlich (30): Gateway & Patches fehlen — Restore unvollständig.
        job_note("Kein System-Backup gefunden — Gateway & Patches übersprungen (unvollständig)")
        return False
    # Neueste nach Änderungszeit, nicht lexikographisch (DD.MM.YYYY-Namen).
    newest_sys = max(sys_zips, key=lambda f: os.path.getmtime(os.path.join(BACKUP_DIR, f)))
    job_note(f"TencentDB komplett: Gateway & Patches aus {newest_sys}")
    if not restore_zip_files(os.path.join(BACKUP_DIR, newest_sys), "system",
                             ["tdai-gateway.yaml", "memorycore-local/"], dry_run):
        return False
    # Gateway neu starten, damit die wiederhergestellte Config greift (27).
    job_note("TencentDB komplett: tdai-Gateway neu starten")
    return run_cmd_stream(["systemctl", "--user", "restart", "tdai-gateway.service"],
                          dry_run) == 0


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


def _install_hermes(dry_run=False, sudo_password=None, update=False):
    """Hermes frisch installieren (pip + Desktop-App). Wird auch von ktquant genutzt."""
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


KTQUANT_PROVIDER_BLOCK = """  radiance:
    api_mode: chat_completions
    base_url: http://127.0.0.1:8089/v1
    context_length: 262144
    discover_models: true
    enabled: true
    model: museglimmer-1.5-30b-ktq
    name: radiance
"""


def register_ktquant_provider(dry_run=False):
    """ktquant als Custom-Provider in ~/.hermes/config.yaml eintragen (15).

    Fügt den providers.radiance-Block ein (falls fehlend) und setzt
    model.default/provider auf ktquant, damit ein frischer Hermes direkt
    ktquant verwenden kann. Textbasiert, ohne YAML-Bibliothek."""
    path = os.path.join(HOME, ".hermes", "config.yaml")
    if not os.path.isfile(path):
        job_note("  Keine config.yaml — Provider-Eintrag übersprungen (Hermes-Import macht das).")
        return True
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    changed = []
    if "  radiance:" not in text:
        lines = text.splitlines(keepends=True)
        idx = next((i for i, ln in enumerate(lines) if ln.startswith("providers:")), None)
        if idx is None:
            job_note("  FEHLER: Kein providers:-Block in config.yaml — Eintrag nicht möglich.")
            return False
        lines.insert(idx + 1, KTQUANT_PROVIDER_BLOCK)
        text = "".join(lines)
        changed.append("providers.radiance eingetragen")
    # model.default / model.provider auf ktquant setzen
    mlines = text.splitlines(keepends=True)
    midx = next((i for i, ln in enumerate(mlines) if ln.startswith("model:")), None)
    if midx is not None:
        end = next((i for i in range(midx + 1, len(mlines)) if mlines[i] and not mlines[i].startswith(" ")), len(mlines))
        for j in range(midx + 1, end):
            if mlines[j].strip().startswith("default:") and "museglimmer-1.5-30b-ktq" not in mlines[j]:
                mlines[j] = "  default: museglimmer-1.5-30b-ktq\n"
                changed.append("model.default = museglimmer-1.5-30b-ktq")
            elif mlines[j].strip().startswith("provider:") and "radiance" not in mlines[j]:
                mlines[j] = "  provider: radiance\n"
                changed.append("model.provider = radiance")
        text = "".join(mlines)
    if not changed:
        job_note("  ktquant-Provider ist bereits eingetragen.")
        return True
    if dry_run:
        job_note(f"  DRY-RUN: würde in config.yaml ändern: {', '.join(changed)}")
        return True
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    job_note(f"  config.yaml aktualisiert: {', '.join(changed)}")
    return True


def _docker_hub_latest_tag(repo):
    """Höchste SemVer-Tag eines Docker-Hub-Repos (30). None bei Fehler."""
    import urllib.request
    try:
        req = urllib.request.Request(
            f"https://hub.docker.com/v2/repositories/{repo}/tags?page_size=100",
            headers={"User-Agent": "backup-suite", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.load(r)
    except Exception:
        return None
    versions = []
    for t in data.get("results", []):
        parts = t.get("name", "").split(".")
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            versions.append((tuple(int(p) for p in parts), t["name"]))
    return max(versions)[1] if versions else None


def install_program(key, dry_run=False, sudo_password=None, update=False):
    """Programm FRISCH aus dem Internet installieren (13b). Keine alten Pakete."""
    kind, value = classify_key(key)
    if kind == "appimage":
        return install_appimage(value, dry_run)
    job_note(f"— Frisch installieren: {key}")
    if key == "hermes":
        return _install_hermes(dry_run, sudo_password, update)
    if key == "ktquant":
        # Hermes zuerst: ohne Hermes kein Provider-Eintrag möglich (15).
        if not shutil.which("hermes"):
            job_note("  Hermes fehlt — installiere zuerst Hermes (mit Desktop-App)…")
            if not _install_hermes(dry_run, sudo_password):
                return False
        if not register_ktquant_provider(dry_run):
            return False
        if not ensure_docker(dry_run, sudo_password):
            return False
        # Immer neueste Version (30): Tag per Docker-Hub-API auflösen,
        # Fallback auf 2.13.0, wenn die API nicht erreichbar ist.
        latest = _docker_hub_latest_tag("stilldeadcode/radiance") or "2.13.0"
        image = f"stilldeadcode/radiance:{latest}"
        if _cmd_ok(["docker", "image", "inspect", image]):
            job_note(f"  Docker-Image {latest} vorhanden — nichts zu tun.")
            return True
        job_note(f"  Ziehe {image} (neueste Version)…")
        return run_cmd_stream(["docker", "pull", image], dry_run) == 0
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
    if kind == "flatpak":
        fid = value
        if not ensure_flatpak(dry_run, sudo_password):
            return False
        if _flatpak_installed(fid):
            job_note(f"  Flatpak {fid} vorhanden — nichts zu tun.")
            return True
        job_note(f"  Flatpak installieren: {fid}")
        return run_cmd_stream(["flatpak", "install", "-y", fid], dry_run) == 0
    if key in ("brave", "mailcraft", "librewolf"):
        pkg = {"brave": "brave-browser", "mailcraft": "mailcraft",
               "librewolf": "librewolf"}[key]
        return _install_dnf_package(pkg, dry_run, sudo_password)
    if kind == "dnf":
        return _install_dnf_package(value, dry_run, sudo_password)
    job_note(f"  Unbekanntes Programm: {key}")
    return False


def restore_program_data(key, dry_run=False):
    """Nur NUTZERDATEN wiederherstellen (13b). Keine Programmdateien, keine alten Pakete."""
    kind, value = classify_key(key)
    if kind == "appimage":
        return restore_appimage_data(value, dry_run)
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
            # Ehrlich: ohne System-ZIP ist camofox_search nicht
            # wiederhergestellt (30) — kein Fake-Erfolg.
            job_note("  Kein System-ZIP — camofox_search fehlt (manuell nötig)")
            return False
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
    if kind == "flatpak":
        return _restore_flatpak_data_dir(value, dry_run)
    if key == "brave":
        items = scan_zips("system")
        if not items:
            job_note("  Kein System-ZIP — Brave-Profil fehlt.")
            return False
        return restore_zip_files(items[0]["path"], "system", ["browser/brave/"], dry_run)
    if key == "mailcraft":
        ok = True
        for tkey in ("mailcraft-files", "mailcraft-share"):
            ok = restore_sync_target(TARGET_BY_KEY[tkey], dry_run) and ok
        return ok
    if key == "librewolf":
        return restore_sync_subdirs(TARGET_BY_KEY["config"], ["librewolf"], dry_run)
    if kind == "dnf":
        # Viele DNF-Pakete haben keinen ~/.config/<paket>-Ordner —
        # das ist ein Skip (keine Daten), kein Fehler.
        if not os.path.isdir(os.path.join(TARGET_BY_KEY["config"]["src"], value)):
            job_note(f"  skip: kein Config-Ordner für {value} — nichts zu tun")
            return True
        return restore_sync_subdirs(TARGET_BY_KEY["config"], [value], dry_run)
    if key in ("corespread", "chatterbox", "esphome"):
        # Projektordner liegt live in der Nextcloud (Werkbank) — kein
        # separater Daten-Restore nötig, aber nur Erfolg melden, wenn
        # der Ordner tatsächlich da ist (sonst: Sync noch nicht fertig).
        expected = {
            "corespread": CORESPREAD_DIR,
            "chatterbox": os.path.join(HOME, "Werkbank", "chatterbox-tts"),
            "esphome": os.path.join(HOME, ".local", "share", "esphome-venv"),
        }[key]
        if not os.path.isdir(expected):
            job_note(f"  FEHLER: {key}-Ordner fehlt ({expected}) — "
                     f"Nextcloud-Sync noch nicht fertig?")
            return False
        job_note(f"  Projektordner liegt live in der Nextcloud (Werkbank) — kein separater Daten-Restore nötig.")
        return True
    job_note(f"  Unbekanntes Programm: {key}")
    return False


def restore_program(key, dry_run=False):
    """Kombiniert (Altpfad): erst frisch installieren, dann nur Daten."""
    return install_program(key, dry_run) and restore_program_data(key, dry_run)


def _github_latest_appimage(repo):
    """Neuestes Release eines GitHub-Repos: x86_64-.AppImage-Asset zurückgeben."""
    import urllib.request
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/releases/latest",
        headers={"User-Agent": "backup-suite", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.load(r)
    assets = [a for a in data.get("assets", [])
              if a["name"].endswith(".AppImage") and not a["name"].endswith(".zsync")]
    x86 = [a for a in assets if "x86_64" in a["name"]]
    pick = (x86 or assets)[0] if (x86 or assets) else None
    return pick, data.get("tag_name")


def install_appimage(key, dry_run=False):
    """AppImage frisch aus dem Internet installieren (14d): neueste GitHub-Release."""
    p = APPIMAGE_BY_KEY.get(key)
    if not p:
        job_note(f"  Unbekanntes AppImage: {key}")
        return False
    job_note(f"— Frisch installieren (AppImage): {p['name']}")
    if not p.get("repo"):
        # Unsloth: kein GitHub-Release — nur manuell (27). Ehrlich melden,
        # statt Erfolg ohne Download vorzutäuschen.
        job_note("  MANUELL nötig: Unsloth-Studio-AppImage von https://unsloth.ai/download/linux")
        job_note("  (Button „Linux AppImage“, x64) herunterladen, nach ~/AppImages/unsloth.appimage")
        job_note("  legen und ausführbar machen (chmod +x).")
        return False
    try:
        asset, tag = _github_latest_appimage(p["repo"])
    except Exception as e:
        job_note(f"  FEHLER: GitHub-API für {p['repo']} nicht erreichbar ({e})")
        return False
    if not asset:
        job_note(f"  FEHLER: Kein .AppImage-Asset im neuesten Release von {p['repo']}")
        return False
    dst = os.path.join(HOME, "AppImages", asset["name"])
    job_note(f"  Neueste Version {tag}: {asset['name']} ({human_size(asset.get('size', 0))})")
    if dry_run:
        job_note(f"  DRY-RUN: würde herunterladen: {asset['browser_download_url']}")
        return True
    import urllib.request
    # Erst nach .tmp herunterladen, dann atomar umbenennen — ein
    # abgebrochener Download hinterlässt keine kaputte AppImage-Datei.
    tmp = dst + ".tmp"
    try:
        req = urllib.request.Request(asset["browser_download_url"],
                                     headers={"User-Agent": "backup-suite"})
        with urllib.request.urlopen(req, timeout=600) as r, open(tmp, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
    except Exception as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        job_note(f"  FEHLER beim Download: {e}")
        return False
    os.replace(tmp, dst)
    os.chmod(dst, 0o755)
    job_note(f"  Gespeichert: {dst}")
    return True


def restore_appimage_data(key, dry_run=False):
    """Nur die einzelne AppImage-Datei aus der Nextcloud-Kopie wiederherstellen."""
    p = APPIMAGE_BY_KEY.get(key)
    if not p:
        job_note(f"  Unbekanntes AppImage: {key}")
        return False
    src = TARGET_BY_KEY["appimages"]["src"]
    fname = _appimage_file(p["match"], base=src)
    if not fname:
        job_note(f"  Keine AppImage-Datei für {p['name']} in der Nextcloud-Kopie.")
        return True
    return restore_sync_subdirs(TARGET_BY_KEY["appimages"], [fname], dry_run)


# ---------- HTTP ----------

def classify_key(key):
    """Zentrale Key-Klassifizierung (30): eine Stelle entscheidet, ob
    ein Key AppImage, kuratiertes Programm, Hermes-Plugin, generisches
    Flatpak (flatpak-*) oder generisches DNF-Paket (dnf-*) ist.
    Alle Dispatch-Stellen (install, data, backup-now, Gate) nutzen
    sie — neue Klassen nur hier erweitern."""
    if key in APPIMAGE_BY_KEY:
        return "appimage", key
    if key in PROGRAM_BY_KEY:
        return "program", key
    if key in HERMES_PLUGINS:
        return "plugin", key
    if key.startswith("flatpak-"):
        return "flatpak", key[len("flatpak-"):]
    if key.startswith("dnf-"):
        return "dnf", key[len("dnf-"):]
    return "unknown", key


def _program_name(key):
    """Anzeigename für jeden Programm-Key — inkl. generischer
    flatpak-*/dnf-*-Programme (27). None, wenn der Key unbekannt ist."""
    kind, value = classify_key(key)
    if kind == "appimage":
        return APPIMAGE_BY_KEY[key]["name"]
    if kind == "program":
        return PROGRAM_BY_KEY[key]["name"]
    if kind == "plugin":
        return HERMES_PLUGINS[key]["name"]
    if kind == "flatpak":
        return next((a["name"] for a in installed_flatpaks() if a["id"] == value), value)
    if kind == "dnf":
        return next((a["name"] for a in dnf_apps() if a["pkg"] == value), value)
    return None

def funktionstest_progress():
    """Fortschritt des laufenden Funktionstests (28) aus der
    Fortschritts-Datei des Tests. Veraltete 'running'-Marken (kein
    Update seit 10 Min) gelten als abgestürzt."""
    path = os.path.join(HOME, ".backup-suite-funktionstest-progress.json")
    try:
        data = json.load(open(path, encoding="utf-8"))
    except Exception:
        return {"running": False, "label": "Noch nie gestartet"}
    if data.get("running") and datetime.now().timestamp() - data.get("updated", 0) > 600:
        data["running"] = False
        data["stale"] = True
    return data

def start_funktionstest():
    """Funktionstest losgelöst starten (28). Dry-Run, schreibt nichts
    außer Fortschritts-Datei + Log. Verweigert bei laufendem Test
    oder laufendem Suite-Job."""
    if funktionstest_progress().get("running"):
        return False, "Funktionstest läuft bereits"
    with _job_lock:
        if _job.get("running"):
            return False, "Es läuft bereits ein Suite-Job — bitte warten"
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                          "_tools", "funktionstest.py")
    if not os.path.isfile(script):
        return False, f"Test-Skript fehlt: {script}"
    log = open(os.path.join(HOME, ".backup-suite-funktionstest.log"), "ab")
    try:
        subprocess.Popen([sys.executable, script], stdout=log, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    except OSError as e:
        return False, str(e)
    return True, "Funktionstest gestartet (Dry-Run)"

class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="text/html; charset=utf-8", cors=False):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if cors:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj, cors=False):
        self._send(code, json.dumps(obj, indent=2), "application/json; charset=utf-8", cors=cors)

    def do_OPTIONS(self):
        self._send(204, b"", cors=True)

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
        elif route == "/api/config":
            key = parse_qs(urlparse(self.path).query).get("key", [""])[0]
            params = entry_params(key)
            if not params:
                self._json(400, {"error": "Unbekannter Eintrag"})
                return
            self._json(200, params)
        elif route == "/api/jobs":
            self._json(200, {"jobs": job_monitor_status()})
        elif route == "/api/funktionstest-progress":
            self._json(200, funktionstest_progress(), cors=True)
        elif route == "/api/timer":
            cfg = read_timer(parse_qs(urlparse(self.path).query).get("key", [""])[0])
            if cfg is None:
                self._json(404, {"ok": False, "error": "Unbekannter Job"})
            else:
                self._json(200, {"ok": True, "timer": cfg})
        elif route == "/api/script":
            s = read_script(parse_qs(urlparse(self.path).query).get("key", [""])[0])
            if s is None:
                self._json(400, {"error": "Unbekanntes Skript"})
            else:
                self._json(200, s)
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
        elif route == "/api/backup-now":
            key = str(payload.get("program", "") or payload.get("target", ""))
            cls, cls_val = classify_key(key)
            if key in PROGRAM_BACKUP:
                kind, value, label = PROGRAM_BACKUP[key]
            elif cls == "flatpak":
                kind, value, label = "sync", "flatpak-data", cls_val
            elif cls == "dnf":
                kind, value, label = "sync", "config", cls_val
            elif key in TARGET_BY_KEY:
                kind, value, label = "sync", key, TARGET_BY_KEY[key]["name"]
            else:
                self._json(400, {"error": f"Kein Backup für: {key!r}"})
                return
            self._start_job("Backup erstellen", label,
                            lambda d: backup_now(d, kind, value), dry_run)
        elif route == "/api/script-save":
            ok, msg = save_script(str(payload.get("key", "")), str(payload.get("content", "")))
            self._json(200 if ok else 400, {"ok": ok, "message": msg})
        elif route == "/api/timer-save":
            ok, msg = save_timer(str(payload.get("key", "")), payload)
            self._json(200 if ok else 400, {"ok": ok, "message": msg})
        elif route == "/api/funktionstest-start":
            ok, msg = start_funktionstest()
            self._json(202 if ok else 409, {"ok": ok, "message": msg}, cors=True)
        elif route == "/api/run-now":
            entry = next((j for j in JOB_MONITOR if j["key"] == str(payload.get("key", ""))), None)
            if not entry:
                self._json(400, {"error": "Unbekannter Job"})
                return
            try:
                r = subprocess.run(["systemctl", "--user", "start", entry["service"]],
                                   capture_output=True, text=True, timeout=60)
                self._json(200 if r.returncode == 0 else 500,
                           {"ok": r.returncode == 0, "message": r.stderr.strip() or entry["name"]})
            except Exception as e:
                self._json(500, {"ok": False, "message": str(e)})
        elif route == "/api/config-save":
            key = str(payload.get("key", ""))
            if not entry_params(key):
                self._json(400, {"error": "Unbekannter Eintrag"})
                return
            hour = str(payload.get("hour", "")).strip()
            if hour not in ("",) and not (hour.isdigit() and 0 <= int(hour) <= 23):
                self._json(400, {"error": "Stunde muss leer oder 0–23 sein"})
                return
            save_suite_config(key, hour, bool(payload.get("active", True)),
                              str(payload.get("note", ""))[:500])
            self._json(200, {"ok": True})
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
            name = _program_name(key)
            if not name:
                self._json(400, {"error": f"Unbekanntes Programm: {key!r}"})
                return
            self._start_job("Programm-Restore", name,
                            lambda d: restore_program(key, d), dry_run)
        elif route == "/api/install-program":
            key = str(payload.get("program", ""))
            name = _program_name(key)
            if not name:
                self._json(400, {"error": f"Unbekanntes Programm: {key!r}"})
                return
            sudo_password = payload.get("sudo_password")
            update = bool(payload.get("update", False))
            self._start_job("Programm frisch installieren", name,
                            lambda d: install_program(key, d,
                                                      sudo_password if isinstance(sudo_password, str) else None,
                                                      update), dry_run)
        elif route == "/api/restore-program-data":
            key = str(payload.get("program", ""))
            name = _program_name(key)
            if not name:
                self._json(400, {"error": f"Unbekanntes Programm: {key!r}"})
                return
            self._start_job("Daten wiederherstellen", name,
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
  .desc3 {{ color: #9aa0a6; font-size: 12px; margin-top: 3px; overflow-wrap: anywhere; }}
  .desc3 b {{ color: #c9ccd1; font-weight: 600; }}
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
  .tm-field {{ display: block; margin: 10px 0; font-size: 13px; }}
  .tm-field select, .tm-field input[type="time"], .tm-field input[type="number"] {{
    width: 100%; box-sizing: border-box; margin-top: 4px; padding: 8px;
    background: #111; color: #fff; border: 1px solid #444; border-radius: 8px; }}
  .tm-field fieldset {{ border: 1px solid #333; border-radius: 8px; padding: 8px 12px; }}
  .tm-field fieldset label {{ margin-right: 12px; }}
  .tm-result {{ font-size: 13px; min-height: 18px; margin: 6px 0; }}
  .tm-result.ok {{ color: #6fd08c; }}
  .tm-result.bad {{ color: #f28b82; }}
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
/* ---- Veeam-Style Schale (17) ---- */
body {{ display: flex; flex-direction: column; height: 100vh; overflow: hidden; }}
.topbar {{ display: flex; align-items: center; gap: 14px; padding: 8px 14px;
  background: #000; border-bottom: 1px solid #262626; flex-wrap: wrap; }}
.search-wrap {{ position: relative; flex: 0 1 380px; min-width: 220px; }}
#suite-search {{ width: 100%; box-sizing: border-box; padding: 7px 12px; background: #000;
  color: #D4D4D4; border: 1px solid #333; border-radius: 999px; font-size: 13px; }}
#suite-search:focus {{ outline: none; border-color: #8b5cf6; }}
#search-suggest {{ position: absolute; top: calc(100% + 6px); left: 0; right: 0; z-index: 60;
  background: #0a0a0a; border: 1px solid #333; border-radius: 10px; overflow: hidden;
  box-shadow: 0 10px 30px rgba(0,0,0,.8); }}
.ss-item {{ padding: 9px 12px; cursor: pointer; display: flex; gap: 10px; align-items: baseline; }}
.ss-item:hover, .ss-item.active {{ background: #1a1a2e; }}
.ss-name {{ font-weight: 600; }}
.ss-kind {{ margin-left: auto; color: #888; font-size: 12px; white-space: nowrap; }}
.ss-none {{ padding: 9px 12px; color: #888; font-size: 13px; }}
.topmeta {{ color: #888; font-size: 13px; }}
.dryrun {{ color: #D4D4D4; font-size: 13px; cursor: pointer; }}
.ribbon {{ background: #050505; border-bottom: 1px solid #262626; padding: 0 12px 8px; }}
.tabs {{ display: flex; gap: 4px; padding-top: 8px; }}
.rtab {{ background: transparent; border: 1px solid transparent; border-bottom: none;
  color: #aaa; padding: 6px 16px; cursor: pointer; border-radius: 6px 6px 0 0; font-size: 14px; }}
.rtab.active {{ background: #111; color: #D4D4D4; border-color: #333; }}
.ribbon-body {{ display: flex; gap: 18px; background: #111; border: 1px solid #333;
  border-radius: 0 8px 8px 8px; padding: 8px 12px; flex-wrap: wrap; }}
.rgroup {{ display: flex; flex-direction: column; gap: 4px; }}
.rbtn {{ display: flex; align-items: center; gap: 8px; background: #000; color: #D4D4D4;
  border: 1px solid #333; border-radius: 6px; padding: 7px 12px; cursor: pointer; font-size: 14px; }}
.rbtn:hover {{ border-color: #8b5cf6; }}
.ricon {{ font-size: 16px; }}
.rlabel {{ color: #888; font-size: 11px; text-transform: uppercase; letter-spacing: .05em; }}
.shell {{ display: flex; flex: 1; min-height: 0; }}
.navpane {{ width: 230px; min-width: 190px; background: #000; border-right: 1px solid #262626;
  display: flex; flex-direction: column; }}
.navtree {{ flex: 1; padding: 12px 8px; display: flex; flex-direction: column; gap: 2px; }}
.navnode {{ padding: 9px 12px; border-radius: 6px; color: #D4D4D4; cursor: pointer; font-size: 14px; }}
.navnode:hover {{ background: #111; }}
.navnode.active {{ background: #1a1030; border-left: 3px solid #8b5cf6; color: #fff; }}
.viewbuttons {{ display: flex; gap: 6px; padding: 10px; border-top: 1px solid #262626; }}
.vbtn {{ flex: 1; background: #111; color: #D4D4D4; border: 1px solid #333; border-radius: 6px;
  padding: 8px 0; cursor: pointer; font-size: 15px; }}
.vbtn.active {{ border-color: #8b5cf6; background: #1a1030; }}
.workarea {{ flex: 1; overflow-y: auto; padding: 16px; min-width: 0; }}
.detailpane {{ width: 320px; min-width: 260px; background: #000; border-left: 1px solid #262626;
  padding: 16px; overflow-y: auto; }}
.detailpane h3 {{ margin: 0 0 10px; }}
.dp-empty {{ color: #888; font-size: 13px; }}
.dp-title {{ font-size: 17px; font-weight: 600; margin-bottom: 6px; }}
.dp-meta {{ color: #888; font-size: 13px; margin-bottom: 12px; }}
.dp-sec {{ margin-bottom: 12px; }}
.dp-sec b {{ color: #8b5cf6; }}
.statusbar {{ display: flex; gap: 18px; align-items: center; padding: 6px 14px;
  background: #000; border-top: 1px solid #262626; color: #888; font-size: 13px; }}
.statusbar .spacer {{ flex: 1; }}
.view-title {{ margin: 0 0 6px; }}
.view-sub {{ color: #888; margin: 0 0 16px; }}
.dashgrid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(250px, 1fr)); gap: 12px; margin-bottom: 16px; }}
.dashcard {{ background: #0a0a0a; border: 1px solid #262626; border-radius: 10px; padding: 14px; }}
.dc-head {{ display: flex; align-items: center; gap: 8px; margin-bottom: 8px; }}
.dc-title {{ flex: 1; font-weight: 600; }}
.dc-value {{ font-size: 20px; font-weight: 700; margin-bottom: 4px; }}
.dc-meta {{ color: #888; font-size: 13px; margin-bottom: 10px; }}
.quickactions {{ display: flex; gap: 10px; flex-wrap: wrap; }}
@media (max-width: 1100px) {{ .detailpane {{ display: none; }} }}
@media (max-width: 800px) {{ .navpane {{ width: 64px; min-width: 64px; }} .navnode {{ font-size: 0; text-align: center; }} .navnode::first-letter {{ font-size: 16px; }} }}
/* ---- Auswahl + Edit-Panel (18) ---- */
.row.selected, .tnode.selected {{ background: #1a1030; border: 1px solid #8b5cf6; border-radius: 8px; }}
/* ---- Job-Monitor (21) ---- */
#jobmonitor {{ background: #0a0a0a; border: 1px solid #1f1f1f; border-radius: 10px; padding: 10px 14px; margin: 0 16px 12px; }}
.jm-head {{ display: flex; align-items: center; gap: 10px; }}
.jm-head h2 {{ margin: 0; font-size: 16px; }}
.jm-updated {{ margin-left: auto; color: #888; font-size: 12px; }}
.jobwrap {{ border-top: 1px solid #1a1a1a; }}
.jobwrap:first-child {{ border-top: none; }}
.jobcard {{ display: flex; align-items: center; gap: 16px; padding: 10px 12px; }}
.jobcard .chev {{ flex-shrink: 0; }}
.schedule-box {{ margin: 0 12px 12px 40px; padding: 10px 14px; background: #050505; border: 1px solid #222; border-radius: 8px; }}
.sb-title {{ font-weight: 600; margin-bottom: 6px; }}
.sb-row {{ color: #aaa; font-size: 13px; margin: 3px 0; }}
.sb-row span {{ color: #D4D4D4; }}
.sb-row code {{ color: #c4b5fd; }}
.jc-main {{ flex: 1; min-width: 0; }}
.jc-name {{ font-weight: 600; }}
.jc-script {{ color: #888; font-size: 13px; }}
.jc-meta {{ color: #aaa; font-size: 13px; }}
.jc-btns {{ display: flex; gap: 8px; flex-shrink: 0; }}
.badge {{ padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600; }}
.badge.ok {{ background: #0d2818; color: #4ade80; }}
.badge.running {{ background: #1a1030; color: #c4b5fd; }}
.badge.error {{ background: #2d1212; color: #f87171; }}
.badge.skipped {{ background: #1f1f1f; color: #aaa; }}
#script-modal .modal-box.wide {{ width: min(880px, 92vw); }}
#sm-content {{ width: 100%; min-height: 420px; background: #000; color: #D4D4D4; border: 1px solid #333; border-radius: 8px; padding: 12px; font-family: monospace; font-size: 13px; }}
.modal-actions {{ display: flex; justify-content: flex-end; gap: 8px; margin-top: 12px; }}
#editpanel {{ background: #0a0a0a; border: 1px solid #8b5cf6; border-radius: 10px; padding: 16px; margin-bottom: 16px; }}
.edit-head {{ display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px; }}
.edit-head h2 {{ margin: 0; }}
.edit-grid {{ display: grid; gap: 8px; max-width: 640px; }}
.edit-row {{ display: flex; gap: 12px; align-items: center; padding: 6px 0; border-bottom: 1px solid #1a1a1a; }}
.edit-label {{ min-width: 210px; color: #888; font-size: 13px; text-transform: uppercase; letter-spacing: .04em; }}
.edit-row .mono {{ font-family: monospace; font-size: 13px; word-break: break-all; }}
.edit-row input[type=text] {{ background: #000; color: #D4D4D4; border: 1px solid #333; border-radius: 6px; padding: 6px 10px; flex: 1; }}
.edit-actions {{ margin-top: 14px; }}
</style>
</head>
<body>
<header class="topbar">
  <div class="brand"><span class="logo">🛡️</span><h1>Backup Suite</h1></div>
  <div class="topmeta">PC — luzciles-fedora · {now}</div>
  <div class="chips">{chips}</div>
  <div class="search-wrap">
    <input type="search" id="suite-search" placeholder="🔍 Suche: z. B. mailcraft, dokumente, amethyst …" autocomplete="off" spellcheck="false">
    <div id="search-suggest" hidden></div>
  </div>
  <label class="dryrun"><input type="checkbox" id="dryrun"> Trockenlauf (nur anzeigen)</label>
  <div id="statusbar"><span id="sb-icon">🟢</span><span id="sb-text">Bereit</span><div id="sb-bar-wrap"><div id="sb-bar"></div></div><span id="sb-error"></span></div>
</header>

<section id="jobmonitor">
  <div class="jm-head">
    <button class="chev" onclick="toggleChildren(this)">▸</button>
    <h2>📊 Job-Monitor — automatische Backups</h2>
    <span id="jm-updated" class="jm-updated"></span>
  </div>
  <div class="tchildren" id="jm-body" hidden><div class="jm-loading">Lade Job-Status …</div></div>
</section>

<div class="ribbon">
  <div class="tabs">
    <button class="rtab active" id="tab-home" onclick="showTab('home')">Home</button>
    <button class="rtab" id="tab-ctx" hidden onclick="showTab('ctx')"></button>
  </div>
  <div class="ribbon-body" id="ribbon-home">
    <div class="rgroup">
      <button class="rbtn" onclick="startJob('/api/check', {{}})"><span class="ricon">🔍</span>Prüfen</button>
      <div class="rlabel">Prüfung</div>
    </div>
    <div class="rgroup">
      <button class="rbtn" onclick="startJob('/api/restore-all', {{dry_run: dryRun()}})"><span class="ricon">↺</span>Alles wiederherstellen</button>
      <div class="rlabel">Wiederherstellung</div>
    </div>
  </div>
  <div class="ribbon-body" id="ribbon-ctx" hidden></div>
</div>

<div id="script-modal" hidden>
  <div class="modal-box wide">
    <h3 id="sm-title">✏️ Skript bearbeiten</h3>
    <div id="sm-path" class="mono"></div>
    <textarea id="sm-content" spellcheck="false"></textarea>
    <div class="modal-actions">
      <button class="btn small" onclick="closeScriptEditor()">Abbrechen</button>
      <button class="btn primary" onclick="saveScriptEditor()">💾 Speichern</button>
    </div>
  </div>
</div>

<div id="timer-modal" hidden>
  <div class="modal-box">
    <h3 id="tm-title">⏱ Zeitplan bearbeiten</h3>
    <p id="tm-current" class="mono"></p>
    <label class="tm-field">Wie oft soll es laufen?
      <select id="tm-freq" onchange="tmFreqChange()">
        <option value="hourly">Stündlich</option>
        <option value="interval">Alle N Stunden</option>
        <option value="daily">Täglich</option>
        <option value="weekly">Wöchentlich (an gewählten Tagen)</option>
      </select>
    </label>
    <label class="tm-field" id="tm-interval-row">Alle wie viele Stunden?
      <input type="number" id="tm-interval" min="1" max="23" value="2">
    </label>
    <label class="tm-field">Ab wann soll es beginnen (Startzeit)?
      <input type="time" id="tm-start" value="02:00">
    </label>
    <fieldset class="tm-field" id="tm-days">
      <legend>An welchen Tagen?</legend>
      <label><input type="checkbox" data-day="Mon"> Mo</label>
      <label><input type="checkbox" data-day="Tue"> Di</label>
      <label><input type="checkbox" data-day="Wed"> Mi</label>
      <label><input type="checkbox" data-day="Thu"> Do</label>
      <label><input type="checkbox" data-day="Fri"> Fr</label>
      <label><input type="checkbox" data-day="Sat"> Sa</label>
      <label><input type="checkbox" data-day="Sun"> So</label>
    </fieldset>
    <label class="tm-field"><input type="checkbox" id="tm-persistent" checked>
      Nach Neustart verpasste Läufe nachholen (Persistent)</label>
    <div id="tm-result" class="tm-result"></div>
    <div class="modal-actions">
      <button class="btn small" onclick="closeTimerEditor()">Abbrechen</button>
      <button class="btn primary" onclick="saveTimerEditor()">💾 Speichern</button>
    </div>
  </div>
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

<div class="shell">
  <nav class="navpane">
    <div class="navtree">
      <div class="navnode active" data-view="overview" onclick="switchView('overview')">📊 Übersicht</div>
      <div class="navnode" data-view="programme" onclick="switchView('programme')">🧩 Programme</div>
      <div class="navnode" data-view="daten" onclick="switchView('daten')">📁 Daten</div>
      <div class="navnode" data-view="backups" onclick="switchView('backups')">💾 Backups</div>
      <div class="navnode" data-view="verlauf" onclick="switchView('verlauf')">🕘 Verlauf</div>
    </div>
    <div class="viewbuttons">
      <button class="vbtn active" data-view="overview" title="Übersicht" onclick="switchView('overview')">📊</button>
      <button class="vbtn" data-view="programme" title="Programme" onclick="switchView('programme')">🧩</button>
      <button class="vbtn" data-view="daten" title="Daten" onclick="switchView('daten')">📁</button>
      <button class="vbtn" data-view="backups" title="Backups" onclick="switchView('backups')">💾</button>
      <button class="vbtn" data-view="verlauf" title="Verlauf" onclick="switchView('verlauf')">🕘</button>
    </div>
  </nav>

  <main class="workarea">
    <div id="editpanel" hidden></div>
    <div class="view" id="view-overview">{view_overview}</div>
    <div class="view" id="view-programme" hidden>{view_programme}</div>
    <div class="view" id="view-daten" hidden>{view_daten}</div>
    <div class="view" id="view-backups" hidden>{view_backups}</div>
    <div class="view" id="view-verlauf" hidden>{view_verlauf}</div>

    <div id="detail" hidden></div>

    <section id="jobsec" hidden>
      <h2>Job: <span id="jobtarget"></span> — <span id="jobstate">läuft…</span></h2>
      <div id="jobprogress-wrap">
        <div id="jobprogress"></div>
      </div>
      <div id="jobstatus">Wird gestartet …</div>
      <pre id="console"></pre>
    </section>
  </main>

  <aside class="detailpane" id="detailpane">
    <h3>Details</h3>
    <p class="dp-empty">Klicke auf einen Eintrag (Programm, Ordner, Backup), um hier seine Beschreibung zu sehen.</p>
  </aside>
</div>

<footer class="statusbar">
  <span>🖥️ PC — luzciles-fedora</span>
  <span id="sb-foot">Bereit</span>
  <span class="spacer"></span>
  <span>Läuft nur lokal auf 127.0.0.1:{port}</span>
  <span>Backups: {backup_dir}</span>
</footer>

<script>
let timer = null;
const $ = (id) => document.getElementById(id);
function dryRun() {{ return $("dryrun").checked; }}

// ---- Veeam-Style Schale (17) ----
const VIEW_DESCS = {{
  overview: ['📊 Übersicht', 'Der Stand aller Sicherungen auf einen Blick.'],
  programme: ['🧩 Programme', 'Alle Programme nach Installationsart — frisch installieren, nur Nutzerdaten wiederherstellen.'],
  daten: ['📁 Daten', 'Deine Ordner wie im Dateimanager — mit Datei-Listen zum Einzel-Restore.'],
  backups: ['💾 Backups', 'Alle Backup-Versionen und Sync-Ziele — einzeln durchsuchen und wiederherstellen.'],
  verlauf: ['🕘 Verlauf', 'Protokolle aller bisherigen Jobs.'],
}};
function switchView(name) {{
  document.querySelectorAll('.view').forEach(v => v.hidden = true);
  const el = $('view-' + name);
  if (el) el.hidden = false;
  document.querySelectorAll('.navnode, .vbtn').forEach(n =>
    n.classList.toggle('active', n.dataset.view === name));
  const d = VIEW_DESCS[name];
  if (d) $('detailpane').innerHTML = '<h3>Details</h3><div class="dp-title">' + d[0] + '</div><p class="dp-meta">' + d[1] + '</p>';
  showTab('home');
}}
function showTab(which) {{
  $('tab-home').classList.toggle('active', which === 'home');
  $('tab-ctx').classList.toggle('active', which === 'ctx');
  $('ribbon-home').hidden = which !== 'home';
  $('ribbon-ctx').hidden = which !== 'ctx';
}}
function setCtxTab(title, groupsHtml) {{
  const t = $('tab-ctx');
  t.textContent = title; t.hidden = false;
  $('ribbon-ctx').innerHTML = groupsHtml;
  showTab('ctx');
}}
// Klick auf eine Zeile (nicht auf Buttons) -> Markierung + Detail-Pane + kontextuelles Ribbon
document.addEventListener('click', (e) => {{
  if (e.target.closest('button, a, input, summary, .chev')) return;
  const row = e.target.closest('.row[data-kind], .tnode[data-kind]');
  if (!row) return;
  document.querySelectorAll('.row.selected, .tnode.selected').forEach(r => r.classList.remove('selected'));
  row.classList.add('selected');
  const nameEl = row.querySelector('.fname, .tname');
  const metaEl = row.querySelector('.fmeta');
  const desc = row.querySelector('.desc3');
  let html = '<h3>Details</h3>';
  if (nameEl) html += '<div class="dp-title">' + nameEl.textContent.trim() + '</div>';
  if (metaEl) html += '<div class="dp-meta">' + metaEl.textContent.trim() + '</div>';
  if (desc) html += desc.innerHTML;
  $('detailpane').innerHTML = html;
  buildCtxTab(row);
}});

function buildCtxTab(row) {{
  const Q = "'";
  const kind = row.dataset.kind;
  const key = row.dataset.key || '';
  const nmEl = row.querySelector('.fname, .tname');
  const nm = nmEl ? nmEl.textContent.trim().replace(/^\S+\s+/, '') : key;
  const G = (label, btns) => '<div class="rgroup">' + btns + '<div class="rlabel">' + label + '</div></div>';
  const B = (icon, text, onclick) => '<button class="rbtn" onclick="' + onclick + '"><span class="ricon">' + icon + '</span>' + text + '</button>';
  if (kind === 'program') {{
    let install = G('Installation', B('📥', 'Programm installieren', 'installProgram(' + Q + key + Q + ', ' + (row.dataset.root === 'true') + ', false)'));
    if (row.dataset.update === 'true') install += G('Update', B('⬆️', 'Update', 'installProgram(' + Q + key + Q + ', false, true)'));
    setCtxTab('Programm · ' + nm,
      install +
      G('Daten', B('💾', 'Daten wiederherstellen', 'startJob(' + Q + '/api/restore-program-data' + Q + ', {{program: ' + Q + key + Q + ', dry_run: dryRun()}})')) +
      G('Backup', B('🛡️', 'Backup erstellen', 'startJob(' + Q + '/api/backup-now' + Q + ', {{program: ' + Q + key + Q + ', dry_run: dryRun()}})')) +
      G('Edit', B('✏️', 'Einstellungen', 'openEditPanel(' + Q + key + Q + ')')));
  }} else if (kind === 'instance') {{
    setCtxTab('Minecraft-Instanz',
      G('Wiederherstellen', B('💾', 'Diese Instanz wiederherstellen', 'startJob(' + Q + '/api/restore-sync-subdirs' + Q + ', {{target: ' + Q + 'prism' + Q + ', subdirs: [' + Q + 'PrismLauncher/instances/' + row.dataset.instance + Q + '], dry_run: dryRun()}})')) +
      G('Backup', B('🛡️', 'Backup erstellen', 'startJob(' + Q + '/api/backup-now' + Q + ', {{target: ' + Q + 'prism' + Q + ', dry_run: dryRun()}})')) +
      G('Edit', B('✏️', 'Einstellungen', 'openEditPanel(' + Q + 'prism' + Q + ')')));
  }} else if (kind === 'game') {{
    setCtxTab('Spiel',
      G('Wiederherstellen', B('💾', 'Dieses Spiel wiederherstellen', 'startJob(' + Q + '/api/restore-sync-subdirs' + Q + ', {{target: ' + Q + 'games' + Q + ', subdirs: [' + Q + row.dataset.game + Q + '], dry_run: dryRun()}})')) +
      G('Backup', B('🛡️', 'Backup erstellen', 'startJob(' + Q + '/api/backup-now' + Q + ', {{target: ' + Q + 'games' + Q + ', dry_run: dryRun()}})')) +
      G('Edit', B('✏️', 'Einstellungen', 'openEditPanel(' + Q + 'games' + Q + ')')));
  }} else if (kind === 'sync') {{
    setCtxTab('Ordner · ' + nm,
      G('Wiederherstellen', B('💾', 'Daten wiederherstellen', 'startJob(' + Q + '/api/restore-sync' + Q + ', {{target: ' + Q + key + Q + ', dry_run: dryRun()}})')) +
      G('Backup', B('🛡️', 'Backup erstellen', 'startJob(' + Q + '/api/backup-now' + Q + ', {{target: ' + Q + key + Q + ', dry_run: dryRun()}})')) +
      G('Inhalt', B('📂', 'Durchsuchen', 'browseSync(' + Q + key + Q + ', ' + Q + Q + ')')) +
      G('Edit', B('✏️', 'Einstellungen', 'openEditPanel(' + Q + key + Q + ')')));
  }} else if (kind === 'ziprow') {{
    const url = row.dataset.zipkind === 'hermes' ? '/api/restore' : '/api/restore-zip';
    let tabs = G('Inhalt', B('📂', 'Durchsuchen', 'browse(' + Q + 'zip' + Q + ', ' + Q + row.dataset.zip + Q + ', ' + Q + Q + ')')) +
      G('Wiederherstellen', B('↺', 'Komplett', 'startJob(' + Q + url + Q + ', {{file: ' + Q + row.dataset.zip + Q + ', dry_run: dryRun()}})'));
    if (row.dataset.zipkind === 'hermes') tabs += G('Schnell', B('💬', 'Nur Sessions', 'startJob(' + Q + '/api/restore-zip-files' + Q + ', {{file: ' + Q + row.dataset.zip + Q + ', paths: [' + Q + 'sessions/' + Q + '], dry_run: dryRun()}})'));
    setCtxTab('Backup-Version', tabs);
  }} else if (kind === 'zip') {{
    const paths = JSON.parse(row.dataset.paths || '[]');
    setCtxTab('Backup-Inhalt',
      G('Wiederherstellen', B('↺', 'Wiederherstellen', 'restoreTreePaths(' + Q + 'zip' + Q + ', ' + Q + row.dataset.zip + Q + ', ' + JSON.stringify(paths) + ')')));
  }}
}}

// ---- Suche mit Autovervollständigung (24) ----
const SS_KIND_LABEL = {{ program: 'Programm', instance: 'Minecraft-Instanz', game: 'Spiel',
  sync: 'Ordner', ziprow: 'Backup-Version', zip: 'Backup-Inhalt', vault: 'Vault' }};
let ssIndex = null, ssSel = -1, ssMatches = [];
function ssBuildIndex() {{
  if (ssIndex) return ssIndex;
  ssIndex = [];
  document.querySelectorAll('.row[data-kind], .tnode[data-kind]').forEach(function (el) {{
    const nm = el.querySelector('.fname, .tname');
    if (!nm) return;
    ssIndex.push({{ el: el, name: nm.textContent.trim(), kind: el.dataset.kind || '',
      key: el.dataset.key || '' }});
  }});
  return ssIndex;
}}
function ssRender() {{
  const box = $('search-suggest');
  if (!ssMatches.length) {{
    box.innerHTML = '<div class="ss-none">Keine Treffer</div>';
    box.hidden = false; return;
  }}
  box.innerHTML = ssMatches.map(function (m, i) {{
    return '<div class="ss-item' + (i === ssSel ? ' active' : '') + '" data-i="' + i + '">' +
      '<span class="ss-name">' + m.name + '</span>' +
      '<span class="ss-kind">' + (SS_KIND_LABEL[m.kind] || m.kind) + '</span></div>';
  }}).join('');
  box.hidden = false;
  box.querySelectorAll('.ss-item').forEach(function (it) {{
    it.addEventListener('mousedown', function (e) {{ e.preventDefault(); ssGo(+it.dataset.i); }});
  }});
}}
function ssGo(i) {{
  const m = ssMatches[i]; if (!m) return;
  $('search-suggest').hidden = true;
  let p = m.el.parentElement;
  while (p) {{
    if (p.classList && p.classList.contains('tchildren') && p.hidden) {{
      p.hidden = false;
      const prev = p.previousElementSibling;
      if (prev) {{ const c = prev.querySelector('.chev'); if (c) c.textContent = '▾'; }}
    }}
    p = p.parentElement;
  }}
  m.el.scrollIntoView({{ block: 'center', behavior: 'smooth' }});
  setTimeout(function () {{ m.el.click(); }}, 60);
  $('suite-search').value = m.name;
}}
function ssQuery(q) {{
  ssSel = -1;
  q = q.trim().toLowerCase();
  if (!q) {{ $('search-suggest').hidden = true; return; }}
  const idx = ssBuildIndex();
  const starts = [], contains = [];
  for (const m of idx) {{
    const hay = (m.name + ' ' + m.key).toLowerCase();
    if (m.name.toLowerCase().startsWith(q) || m.key.toLowerCase().startsWith(q)) starts.push(m);
    else if (hay.includes(q)) contains.push(m);
  }}
  ssMatches = starts.concat(contains).slice(0, 8);
  ssRender();
}}
document.addEventListener('DOMContentLoaded', function () {{
  const input = $('suite-search');
  if (!input) return;
  input.addEventListener('input', function () {{ ssQuery(input.value); }});
  input.addEventListener('keydown', function (e) {{
    if (e.key === 'ArrowDown' && ssMatches.length) {{ e.preventDefault(); ssSel = Math.min(ssSel + 1, ssMatches.length - 1); ssRender(); }}
    else if (e.key === 'ArrowUp' && ssMatches.length) {{ e.preventDefault(); ssSel = Math.max(ssSel - 1, 0); ssRender(); }}
    else if (e.key === 'Enter' && ssMatches.length) {{ e.preventDefault(); ssGo(ssSel >= 0 ? ssSel : 0); }}
    else if (e.key === 'Escape') {{ $('search-suggest').hidden = true; input.blur(); }}
  }});
  document.addEventListener('click', function (e) {{
    if (!e.target.closest('.search-wrap')) $('search-suggest').hidden = true;
  }});
}});

// ---- Job-Monitor (21): automatische Backups ----
async function loadJobs() {{
  try {{
    const r = await (await fetch('/api/jobs')).json();
    renderJobs(r.jobs || []);
    $('jm-updated').textContent = 'aktualisiert ' + new Date().toLocaleTimeString('de-DE');
  }} catch (e) {{ /* Server noch nicht da */ }}
}}
function jmBadge(j) {{
  if (j.status === 'läuft') return '<span class="badge running">● läuft</span>';
  if (j.status === 'Fehler') return '<span class="badge error">✘ Fehler</span>';
  if (j.skipped) return '<span class="badge skipped">⏭ übersprungen (keine Änderung)</span>';
  return '<span class="badge ok">✓ ok</span>';
}}
function jmDur(s) {{
  if (s === null || s === undefined) return '—';
  return s < 60 ? s + ' s' : Math.floor(s / 60) + ' min ' + (s % 60) + ' s';
}}
function renderJobs(jobs) {{
  $('jm-body').innerHTML = jobs.map(function (j) {{
    var s = j.schedule || {{}};
    return '<div class="jobwrap"><div class="jobcard">' +
      '<button class="chev" onclick="toggleChildren(this)">▸</button>' +
      '<div class="jc-main">' +
      '<div class="jc-name">' + j.name + ' ' + jmBadge(j) + '</div>' +
      '<div class="jc-script">' + j.script + ' · ' + j.desc + '</div>' +
      '<div class="jc-meta">Letzte Ausführung: ' + j.last + ' · Dauer: ' + jmDur(j.duration_s) +
      ' · Nächster Start: ' + j.next + '</div></div>' +
      '<div class="jc-btns">' +
      '<button class="btn small" onclick="openScriptEditor(' + "'" + j.key + "'" + ')">✏️ Bearbeiten</button>' +
      '<button class="btn small" onclick="runJobNow(' + "'" + j.key + "'" + ', ' + "'" + j.name + "'" + ')">▶ Jetzt ausführen</button>' +
      '</div></div>' +
      '<div class="tchildren" hidden><div class="schedule-box">' +
      '<div class="sb-title">⏱ Zeitplan (systemd-Timer)</div>' +
      '<div class="sb-row"><span>Timer-Unit:</span> <code>' + (s.timer_unit || '—') + '</code></div>' +
      '<div class="sb-row"><span>Zeitplan:</span> <strong>' + (s.human || '—') + '</strong> <code>(' + (s.oncalendar || '—') + ')</code>' +
      (s.persistent ? ' · Persistent (Nachlauf nach Neustart)' : '') +
      (s.randomized_delay ? ' · Zufallsverzögerung: ' + s.randomized_delay : '') + '</div>' +
      '<div class="sb-row"><span>Timer aktiv:</span> ' + (j.timer_active ? '✓ ja' : '✘ nein') +
      ' · Nächster Lauf: ' + j.next + '</div>' +
      '<div class="sb-row"><span>Service-Unit:</span> <code>' + (s.service_unit || '—') + '</code>' +
      ' · Typ: ' + (s.type || '—') + '</div>' +
      '<div class="sb-row"><span>Startet:</span> <code>' + (s.exec_start || '—') + '</code></div>' +
      (s.description ? '<div class="sb-row"><span>Beschreibung:</span> ' + s.description + '</div>' : '') +
      '<div class="sb-row"><button class="btn small" onclick="openTimerEditor(' + "'" + j.key + "'" + ')">✏️ Zeitplan bearbeiten</button></div>' +
      '</div></div></div>';
  }}).join('');
}}
let smKey = null;
async function openScriptEditor(key) {{
  const r = await (await fetch('/api/script?key=' + encodeURIComponent(key))).json();
  if (r.error) {{ alert(r.error); return; }}
  smKey = key;
  $('sm-title').textContent = '✏️ ' + r.name + ' bearbeiten';
  $('sm-path').textContent = r.path;
  $('sm-content').value = r.content;
  $('script-modal').hidden = false;
}}
function closeScriptEditor() {{ $('script-modal').hidden = true; }}

// ---- Zeitplan-Editor (25): systemd-Timer per GUI bearbeiten ----
let tmKey = null;
function tmFreqChange() {{
  const f = $('tm-freq').value;
  $('tm-interval-row').hidden = f !== 'interval';
  $('tm-days').hidden = f !== 'weekly';
}}
async function openTimerEditor(key) {{
  const r = await (await fetch('/api/timer?key=' + encodeURIComponent(key))).json();
  if (!r.ok) {{ alert(r.error || 'Fehler'); return; }}
  tmKey = key;
  const t = r.timer;
  $('tm-title').textContent = '⏱ Zeitplan: ' + t.name;
  $('tm-current').textContent = 'Aktuell: ' + t.human + '  (' + t.raw + ')';
  $('tm-freq').value = t.freq;
  $('tm-interval').value = t.interval || 1;
  $('tm-start').value = t.start || '00:00';
  document.querySelectorAll('#tm-days input[data-day]').forEach(function (cb) {{
    cb.checked = (t.days || []).includes(cb.dataset.day);
  }});
  $('tm-persistent').checked = !!t.persistent;
  $('tm-result').textContent = ''; $('tm-result').className = 'tm-result';
  tmFreqChange();
  $('timer-modal').hidden = false;
}}
function closeTimerEditor() {{ $('timer-modal').hidden = true; }}
async function saveTimerEditor() {{
  if (!tmKey) return;
  const days = [...document.querySelectorAll('#tm-days input[data-day]:checked')].map(cb => cb.dataset.day);
  const payload = {{ key: tmKey, freq: $('tm-freq').value,
    interval: parseInt($('tm-interval').value, 10) || 1,
    start: $('tm-start').value || '00:00', days: days,
    persistent: $('tm-persistent').checked }};
  const res = await fetch('/api/timer-save', {{ method: 'POST',
    headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify(payload) }});
  const r = await res.json();
  const out = $('tm-result');
  out.textContent = r.ok ? '✓ ' + r.message : '✘ ' + r.message;
  out.className = 'tm-result ' + (r.ok ? 'ok' : 'bad');
  if (r.ok) loadJobs();
}}
async function saveScriptEditor() {{
  const r = await fetch('/api/script-save', {{ method: 'POST',
    headers: {{ 'Content-Type': 'application/json' }},
    body: JSON.stringify({{ key: smKey, content: $('sm-content').value }}) }});
  const j = await r.json();
  if (j.ok) {{ closeScriptEditor(); alert('Gespeichert. ' + (j.message || '')); }}
  else alert(j.message || 'Speichern fehlgeschlagen.');
}}
async function runJobNow(key, name) {{
  if (!confirm(name + ' jetzt ausführen? (echtes Backup, kein Trockenlauf)')) return;
  const r = await fetch('/api/run-now', {{ method: 'POST',
    headers: {{ 'Content-Type': 'application/json' }}, body: JSON.stringify({{ key: key }}) }});
  const j = await r.json();
  alert(j.ok ? name + ' gestartet.' : ('Fehler: ' + (j.message || 'unbekannt')));
  setTimeout(loadJobs, 2000);
}}
loadJobs();
setInterval(loadJobs, 15000);

// ---- Edit-Panel (18): Backup-Parameter wie Veeams Edit-Job ----
async function openEditPanel(key) {{
  let p;
  try {{ p = await (await fetch('/api/config?key=' + encodeURIComponent(key))).json(); }}
  catch (e) {{ alert('Einstellungen konnten nicht geladen werden.'); return; }}
  if (p.error) {{ alert(p.error); return; }}
  const ep = $('editpanel');
  ep.hidden = false;
  ep.innerHTML =
    '<div class="edit-head"><h2>✏️ Einstellungen: ' + p.name + '</h2>' +
    '<button class="btn small" onclick="closeEditPanel()">✕ Schließen</button></div>' +
    '<div class="edit-grid">' +
    '<div class="edit-row"><span class="edit-label">Art</span><span>' + p.kind + '</span></div>' +
    '<div class="edit-row"><span class="edit-label">Installationsart</span><span>' + p.install_type + '</span></div>' +
    '<div class="edit-row"><span class="edit-label">Daten-Ordner</span><span class="mono">' + p.data_path + '</span></div>' +
    '<div class="edit-row"><span class="edit-label">Backup-Speicherort</span><span class="mono">' + p.backup_dest + '</span></div>' +
    '<div class="edit-row"><span class="edit-label">Zeitplan</span><span>' + p.schedule + '</span></div>' +
    '<label class="edit-row"><span class="edit-label">Backup-Zeit (Stunde 0–23)</span>' +
    '<input id="ep-hour" type="text" inputmode="numeric" placeholder="leer = jede Stunde" value="' + (p.hour || '') + '"></label>' +
    '<label class="edit-row"><span class="edit-label">Backup aktiv</span>' +
    '<input id="ep-active" type="checkbox"' + (p.active ? ' checked' : '') + '></label>' +
    '<label class="edit-row"><span class="edit-label">Notiz</span>' +
    '<input id="ep-note" type="text" value="' + (p.note || '').replace(/"/g, '&quot;') + '"></label>' +
    '</div>' +
    '<div class="edit-actions"><button class="btn primary" onclick="saveEditPanel(' + "'" + key + "'" + ')">💾 Speichern</button></div>';
  ep.scrollIntoView({{behavior: 'smooth', block: 'start'}});
}}
function closeEditPanel() {{ $('editpanel').hidden = true; }}
async function saveEditPanel(key) {{
  const body = {{ key: key,
    hour: $('ep-hour').value.trim(),
    active: $('ep-active').checked,
    note: $('ep-note').value }};
  const r = await fetch('/api/config-save', {{ method: 'POST',
    headers: {{ 'Content-Type': 'application/json' }}, body: JSON.stringify(body) }});
  const j = await r.json();
  if (j.ok) {{ closeEditPanel(); alert('Einstellungen gespeichert.'); }}
  else alert(j.error || 'Speichern fehlgeschlagen.');
}}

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
  const host = btn.closest('.tnode, .row, .jobcard');
  const box = host ? host.nextElementSibling : btn.parentElement.nextElementSibling;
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
        # Neueste nach Änderungszeit, nicht lexikographisch (DD.MM.YYYY-Namen).
        sz = max(sys_zips, key=lambda f: os.path.getmtime(os.path.join(BACKUP_DIR, f)))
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
<p><b>So benutzt du es:</b> Klicke auf ein Programm — es wird violett markiert und oben erscheint das Menü: <b>Programm installieren</b> holt die neueste Version direkt aus dem Internet, <b>Daten wiederherstellen</b> holt nur deine eigenen Daten zurück (Einstellungen, Profile, Notizen), <b>Backup erstellen</b> sichert nur dieses Programm, <b>Einstellungen</b> regelt Backup-Zeit und Speicherort. Hermes hat zusätzlich einen <b>Update</b>-Schalter. Unterprogramme (z. B. Minecraft-Instanzen) klappst du mit dem Pfeil direkt unter dem Programm auf.</p>
<p><b>Unten bei „Daten"</b> findest du die Ordner, wie du sie im Dateimanager siehst — nur gesicherte Inhalte lassen sich wiederherstellen.</p>""",
    "mirror": """<p><b>Was ist das?</b> Eine zweite Kopie aller ZIP-Backups auf einer zweiten Festplatte im PC. Die erste Kopie liegt in der Nextcloud — diese zweite Kopie liegt zusätzlich auf der zweiten Platte, falls die erste mal nicht erreichbar ist.</p>
<p><b>Wie läuft das?</b> Stündlich wird geprüft, ob es neue Backups gibt. Nur wenn es neue gibt, werden sie auf die zweite Platte kopiert.</p>""",
    "quellen": """<p><b>Was ist das?</b> Hier liegen die Quellen, aus denen die Daten kommen: die ZIP-Backups (Momentaufnahmen) und der Nextcloud-Sync (immer aktuelle Kopie).</p>
<p><b>Wichtig:</b> Du musst hier normalerweise nichts tun. Alles, was du wiederherstellen willst, findest du oben im PC-Baum — nach Programm sortiert. Die Quellen sind nur der Weg „woher", falls du eine bestimmte Version oder einen einzelnen Ordner brauchst.</p>""",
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


def desc3_html(was, macht, beinhaltet):
    """Was ist das? / Was macht es? / Was steckt drin? — in natürlicher Sprache."""
    parts = []
    if was:
        parts.append(f"<b>Was ist das?</b> {html.escape(was)}")
    if macht:
        parts.append(f"<b>Was macht es?</b> {html.escape(macht)}")
    if beinhaltet:
        parts.append(f"<b>Was steckt drin?</b> {html.escape(beinhaltet)}")
    return f'<div class="desc3">{"<br>".join(parts)}</div>' if parts else ""


def _newest_zip_name(kind):
    items = scan_zips(kind)
    return items[0]["name"] if items else None


def _cat_arr(paths):
    return "[" + ",".join("'" + html.escape(p, quote=True) + "'" for p in paths) + "]"


def hermes_subtree_html():
    """Hermes-Unterkategorien (14b): alle Hermes-Teile an einem Ort, aufklappbar."""
    hz, sz, wz = _newest_zip_name("hermes"), _newest_zip_name("system"), _newest_zip_name("webui")
    rows = ""
    for c in ZIP_CATEGORIES["hermes"]:
        if not hz:
            rows += f"""<div class="tnode" style="padding-left:20px"><span class="icon">{c['icon']}</span><span class="tname">{html.escape(c['title'])}</span><span class="tmeta">kein Hermes-Backup vorhanden</span></div>{desc3_html(c.get('was'), c.get('macht'), c.get('beinhaltet'))}"""
            continue
        arr = _cat_arr(c["paths"])
        rows += f"""<div class="tnode" data-kind="zip" data-zip="{html.escape(hz, quote=True)}" data-paths='{json.dumps(c["paths"], ensure_ascii=False)}' style="padding-left:20px; align-items:flex-start">
  <button class="chev" onclick="expandCategory(this, '{html.escape(hz, quote=True)}', {arr}, '{c.get('expand', '')}', '{c.get('catalog', '')}')">▸</button>
  <span class="icon">{c['icon']}</span>
  <div style="flex:1; min-width:0"><div class="tname">{html.escape(c['title'])}</div>{desc3_html(c.get('was'), c.get('macht'), c.get('beinhaltet'))}</div>
</div><div class="tchildren" hidden></div>"""
    # Gateway & Code-Patches (System-ZIP)
    if sz:
        arr = _cat_arr(["tdai-gateway.yaml", "memorycore-local/"])
        rows += f"""<div class="tnode" data-kind="zip" data-zip="{html.escape(sz, quote=True)}" data-paths='["tdai-gateway.yaml", "memorycore-local/"]' style="padding-left:20px; align-items:flex-start">
  <button class="chev" onclick="expandCategory(this, '{html.escape(sz, quote=True)}', {arr}, 'memorycore-local/', '')">▸</button>
  <span class="icon">🔧</span>
  <div style="flex:1; min-width:0"><div class="tname">Gateway &amp; Code-Patches</div>{desc3_html('Die Verbindung zum Speicher (Gateway) plus die nötigen Korrekturen am Code.', 'Stellt Gateway-Config und Code-Patches wieder her, damit die Erinnerungen laufen.', 'tdai-gateway.yaml und memorycore-local/ (lokale Patches).')}</div>
</div><div class="tchildren" hidden></div>"""
    else:
        rows += '<div class="tnode" style="padding-left:20px"><span class="icon">🔧</span><span class="tname">Gateway &amp; Code-Patches</span><span class="tmeta">kein System-Backup vorhanden</span></div>'
    # WebUI (WebUI-ZIP)
    if wz:
        arr = _cat_arr(["hermes-webui/"])
        rows += f"""<div class="tnode" data-kind="zip" data-zip="{html.escape(wz, quote=True)}" data-paths='["hermes-webui/"]' style="padding-left:20px; align-items:flex-start">
  <button class="chev" onclick="expandCategory(this, '{html.escape(wz, quote=True)}', {arr}, 'hermes-webui/', '')">▸</button>
  <span class="icon">🌐</span>
  <div style="flex:1; min-width:0"><div class="tname">WebUI</div>{desc3_html('Die Web-Oberfläche, über die du Hermes im Browser nutzt.', 'Stellt Quellcode und Einstellungen der WebUI wieder her.', 'hermes-webui Quellcode, Config und Start-Skripte.')}</div>
</div><div class="tchildren" hidden></div>"""
    else:
        rows += '<div class="tnode" style="padding-left:20px"><span class="icon">🌐</span><span class="tname">WebUI</span><span class="tmeta">kein WebUI-Backup vorhanden</span></div>'
    # Camofox: Hermes-Plugin/Skill (Anti-Detect-Browser)
    camo_status = _prog_camofox_status()
    rows += f"""<div class="tnode" data-kind="program" data-key="camofox" data-root="false" style="padding-left:20px; align-items:flex-start">
  <span class="icon">🥷</span>
  <div style="flex:1; min-width:0"><div class="tname">Camofox (Plugin)</div>{desc3_html('Ein Browser, der Webseiten so besucht, als wärst du ein normaler Besucher — für Recherchen, die sonst blockiert werden.', 'Sucht im Internet und holt Seiteninhalte für Hermes; frisch installieren lädt das camoufox-Paket aus dem Internet.', 'Das Such-Skript camofox_search (aus System-ZIP) und die Browser-Einstellungen.')}</div>
  <span class="tmeta">{html.escape(camo_status)}</span>
</div>"""
    return rows


def amethyst_subtree_html():
    """Amethyst-Unterbaum (14c): Config/Share/Flatpak-Daten + Spiele live aus dem Ordner."""
    rows = ""
    for key in ("amethyst-config", "amethyst-share", "amethyst-flatpak"):
        t = TARGET_BY_KEY[key]
        rows += f"""<div class="tnode" data-kind="sync" data-key="{t['key']}" style="padding-left:20px; align-items:flex-start">
  <button class="chev" onclick="toggleTree('sync', '{t['key']}')">▸</button>
  <span class="icon">📁</span>
  <div style="flex:1; min-width:0"><div class="tname">{html.escape(t['name'])}</div>{desc3_html(t.get('was'), t.get('macht'), t.get('beinhaltet'))}</div>
</div><div class="tree" id="tree-sync-{re.sub(r'[^a-zA-Z0-9]', '_', t['key'])}" hidden></div>"""
    # Games: live aus dem Sync-Quellordner lesen
    games_dir = TARGET_BY_KEY["games"]["src"]
    games = []
    if os.path.isdir(games_dir):
        games = sorted(d for d in os.listdir(games_dir)
                       if os.path.isdir(os.path.join(games_dir, d)))
    game_rows = ""
    for g in games:
        gpath = os.path.join(games_dir, g)
        game_rows += f"""<div class="tnode" data-kind="game" data-key="games" data-game="{html.escape(g, quote=True)}" style="padding-left:40px; align-items:flex-start">
  <button class="chev" onclick="expandNode(this, 'sync', 'games', '{html.escape(g, quote=True)}')">▸</button>
  <span class="icon">🎮</span>
  <div style="flex:1; min-width:0"><div class="tname">{html.escape(g)}</div>{desc3_html(f"Das gemoddete Mod-Profil für das Spiel {g} — mit allen aktiven Mods und Einstellungen.", 'Stellt nur dieses Spiel wieder her: Mods, Profile und Einstellungen.', 'Mods, Profile, Deploy-Status und Einstellungen für ' + g + '.')}</div>
  <span class="tmeta">{disk_size(gpath)}</span>
</div><div class="tchildren" hidden></div>"""
    rows += f"""<div class="tnode" data-kind="sync" data-key="games" style="padding-left:20px">
  <button class="chev" onclick="toggleChildren(this)">▸</button>
  <span class="icon">🎮</span><span class="tname">Games</span>
  <span class="tmeta">{len(games)} Spiele · Mod-Profile mit aktiven Mods und Settings</span>
</div>
<div class="tchildren" hidden>{game_rows or '<div class="empty">Keine Spiele gefunden.</div>'}</div>"""
    return rows


def _amethyst_variant():
    """Aktuelle Amethyst-Installationsart: nur die installierte wird gezeigt.

    Nur Flatpak installiert -> 'flatpak'; AppImage installiert (auch wenn
    beides da ist) -> 'appimage' (README listet AppImage zuerst); keines ->
    'appimage' als Installationsziel. Mods/Games liegen in ~/Games/Amethyst
    für beide; Config unterscheidet sich (AppImage: ~/.config +
    ~/.local/share, Flatpak: sandboxed ~/.var/app/.../data)."""
    flat = _flatpak_installed("io.github.Amethyst.ModManager")
    app = _appimage_file("amethyst") is not None
    if flat and not app:
        return "flatpak"
    return "appimage"


def prism_instances_html():
    """Minecraft-Instanzen des Prism Launchers als Untermenü (live gelesen)."""
    t = TARGET_BY_KEY["prism"]
    for base in (t["dst"], t["src"]):
        idir = os.path.join(base, "PrismLauncher", "instances")
        if os.path.isdir(idir):
            break
    else:
        return '<div class="empty">Keine Instanzen gefunden.</div>'
    rows = ""
    for name in sorted(d for d in os.listdir(idir)
                       if os.path.isdir(os.path.join(idir, d))):
        rows += f"""<div class="tnode" data-kind="instance" data-key="prism" data-instance="{html.escape(name, quote=True)}" style="padding-left:40px; align-items:flex-start">
  <span class="icon">⛏️</span>
  <div style="flex:1; min-width:0"><div class="tname">{html.escape(name)}</div>{desc3_html('Eine Minecraft-Instanz mit eigener Version, Mods und gespeicherter Welt.', 'Stellt nur diese Instanz wieder her.', 'Version, Mods, Einstellungen und gespeicherte Welt von ' + name + '.')}</div>
</div>"""
    return rows or '<div class="empty">Keine Instanzen gefunden.</div>'


def pc_programme_html():
    """Programme-Teil des PC-Baums (13c): nach Installationsart sortiert."""
    prog_html = ""
    amethyst_variant = _amethyst_variant()
    for group_key, group_title, group_desc in PROGRAM_GROUPS:
        if group_key == "appimage":
            rows = ""
            for p in APPIMAGE_PROGRAMS:
                if p["key"] == "appimage-amethyst" and amethyst_variant == "flatpak":
                    continue  # Amethyst nur einmal: Flatpak ist die aktuelle Art
                status = _prog_appimage_status(p["match"])
                rows += f"""<div class="row" data-kind="program" data-key="{p['key']}" data-root="false">
  <div class="row-main">
    <span class="fname">{'<button class="chev" onclick="toggleChildren(this)">▸</button>' if p['key'] == 'appimage-amethyst' else ''}<span class="icon">{p.get('icon', '📦')}</span> {html.escape(p['name'])} <a href="https://github.com/{html.escape(p['repo'])}" target="_blank" rel="noopener" class="ghl">🔗 GitHub</a></span>
    <span class="fmeta">{html.escape(p.get('desc', ''))} · {html.escape(status)}</span>
    {desc3_html(p.get('was'), p.get('macht'), p.get('beinhaltet'))}
  </div>
</div>""" if p.get("repo") else f"""<div class="row" data-kind="program" data-key="{p['key']}" data-root="false">
  <div class="row-main">
    <span class="fname">{'<button class="chev" onclick="toggleChildren(this)">▸</button>' if p['key'] == 'appimage-amethyst' else ''}<span class="icon">{p.get('icon', '📦')}</span> {html.escape(p['name'])} <a href="https://unsloth.ai/download/linux" target="_blank" rel="noopener" class="ghl">🔗 Download</a></span>
    <span class="fmeta">{html.escape(p.get('desc', ''))} · {html.escape(status)}</span>
    {desc3_html(p.get('was'), p.get('macht'), p.get('beinhaltet'))}
  </div>
</div>"""
                if p["key"] == "appimage-amethyst":
                    rows += f"""<div class="tchildren" hidden>
{amethyst_subtree_html()}
</div>"""
            prog_html += f"""<div class="tnode" style="padding-left:0">
  <button class="chev" onclick="toggleChildren(this)">▸</button>
  <span class="icon">{group_title.split()[0]}</span><span class="tname">{html.escape(group_title)}</span>
  <span class="tmeta">{html.escape(group_desc)} · {len(APPIMAGE_PROGRAMS)} Programme</span>
</div>
<div class="tchildren" hidden>
{rows}
</div>"""
            continue
        members = [p for p in PROGRAMS if p["install_type"] == group_key]
        if group_key == "flatpak" and amethyst_variant != "flatpak":
            members = [p for p in members if p["key"] != "amethyst"]
        if group_key == "flatpak":
            members = members + [flatpak_program_entry(a) for a in installed_flatpaks()]
        if group_key == "dnf":
            members = members + [dnf_program_entry(a) for a in dnf_apps()]
        if not members:
            continue
        rows = ""
        for p in members:
            try:
                status = p["status"]()
            except Exception:
                status = "unbekannt"
            has_subtree = p["key"] in ("hermes", "amethyst", "prism", "obsidian")
            chev = ('<button class="chev" onclick="toggleChildren(this)">▸</button> '
                    if has_subtree else "")
            rows += f"""<div class="row" data-kind="program" data-key="{p['key']}" data-root="{str(p.get('root', False)).lower()}" data-update="{str(bool(p.get('update'))).lower()}">
  <div class="row-main">
    <span class="fname">{chev}<span class="icon">{p.get('icon', '🧩')}</span> {html.escape(p['name'])}</span>
    <span class="fmeta">{html.escape(p.get('desc', ''))} · Daten: {html.escape(p.get('data', ''))} · {html.escape(status)}</span>
    {desc3_html(p.get('was'), p.get('macht'), p.get('beinhaltet'))}
  </div>
</div>"""
            if p["key"] == "hermes":
                rows += f"""<div class="tchildren" hidden>
{('<div class="tnode" style="padding-left:20px"><span class="icon">🧠</span><span class="tname">Alle Hermes-Daten</span>'
  ' <span class="tmeta">Erinnerungen, Sessions, Skills, Plugins, Aufgaben, Systemdaten, Gateway, WebUI</span></div>') + hermes_subtree_html()}
</div>"""
            if p["key"] == "amethyst":
                rows += f"""<div class="tchildren" hidden>
{('<div class="tnode" style="padding-left:20px"><span class="icon">🎮</span><span class="tname">Alle Amethyst-Daten</span>'
  ' <span class="tmeta">Config, Share, Flatpak-Daten und alle Spiele</span></div>') + amethyst_subtree_html()}
</div>"""
            if p["key"] == "prism":
                rows += f"""<div class="tchildren" hidden>
{('<div class="tnode" style="padding-left:20px"><span class="icon">⛏️</span><span class="tname">Minecraft-Instanzen</span>'
  ' <span class="tmeta">Jede Instanz einzeln wiederherstellbar</span></div>') + prism_instances_html()}
</div>"""
            if p["key"] == "obsidian":
                vault_rows = "".join(
                    f"""<div class="tnode" data-kind="sync" data-key="obsidian-vault" style="padding-left:24px; align-items:flex-start">
  <span class="icon">🗂️</span>
  <div style="flex:1; min-width:0"><div class="tname">{html.escape(v['name'])}</div>
    <span class="fmeta">{html.escape(v['path'])} · {v['size']}{' · geöffnet' if v['open'] else ''}</span>
    {desc3_html('Dein Notizen-Vault mit allen Notizen, Plugins und der Arbeitsplatz-Anordnung.', 'Stellt den kompletten Vault wieder her, inkl. Plugins und Einstellungen.', 'Alle Notizen, Plugins, Workspace-Einstellungen und das .obsidian-Verzeichnis.')}
  </div>
</div>""" for v in obsidian_vaults())
                rows += f"""<div class="tchildren" hidden>
<div class="tnode" style="padding-left:20px"><span class="icon">🗂️</span><span class="tname">Vaults</span>
 <span class="tmeta">Jeder Vault einzeln wiederherstellbar</span></div>
{vault_rows}
</div>"""
        prog_html += f"""<div class="tnode" style="padding-left:0">
  <button class="chev" onclick="toggleChildren(this)">▸</button>
  <span class="icon">{group_title.split()[0]}</span><span class="tname">{html.escape(group_title)}</span>
  <span class="tmeta">{html.escape(group_desc)} · {len(members)} Programme</span>
</div>
<div class="tchildren" hidden>
{rows}
</div>"""
    return prog_html


def pc_daten_html():
    """Daten-Teil des PC-Baums (13c): wie im Dateimanager."""
    sys_zips = scan_zips("system")
    sys_zip = sys_zips[0]["name"] if sys_zips else None
    werkbank_link = os.readlink(os.path.join(HOME, "Werkbank")) if os.path.islink(os.path.join(HOME, "Werkbank")) else "—"

    def daten_row(name, meta, was="", macht="", beinhaltet="", tree_key=None,
                  zip_file=None, zip_paths=None):
        chev = (f'<button class="chev" onclick="toggleTree(\'sync\', \'{tree_key}\')">▸</button> '
                if tree_key else "")
        tree = (f'<div class="tree" id="tree-sync-{re.sub(r"[^a-zA-Z0-9]", "_", tree_key)}" hidden></div>'
                if tree_key else "")
        if zip_file:
            attrs = (f' data-kind="zip" data-zip="{html.escape(zip_file, quote=True)}"'
                     f' data-paths=\'{json.dumps(zip_paths or [], ensure_ascii=False)}\'')
        elif tree_key:
            attrs = f' data-kind="sync" data-key="{tree_key}"'
        else:
            attrs = ""
        return f"""<div class="row"{attrs} style="padding-left:24px">
  <div class="row-main">
    <span class="fname">{chev}📁 {html.escape(name)}</span>
    <span class="fmeta">{html.escape(meta)}</span>
    {desc3_html(was, macht, beinhaltet)}
  </div>
</div>{tree}"""

    daten = daten_row("Schreibtisch", "gesichert (Nextcloud-Sync)",
                      was="Dein Schreibtisch-Ordner mit losen Dateien.",
                      macht="Stellt die Schreibtisch-Dateien wieder her — einzeln oder alle.",
                      beinhaltet="Alle Dateien auf dem Schreibtisch.",
                      tree_key="desktop") + \
        daten_row("Dokumente", "gesichert (Nextcloud-Sync)",
                  was="Deine eigenen Dokumente aus dem Ordner Dokumente.",
                  macht="Stellt alle Dokumente wieder her.",
                  beinhaltet="Alle Dateien im Ordner Dokumente (ohne MailCraft Files).",
                  tree_key="dokumente") + \
        daten_row("Downloads", "gesichert (Nextcloud-Sync)",
                  was="Dein Download-Ordner für heruntergeladene Dateien.",
                  macht="Stellt heruntergeladene Dateien wieder her — einzeln oder alle.",
                  beinhaltet="Alle Dateien im Download-Ordner.",
                  tree_key="downloads") + \
        daten_row("Musik", "gesichert (Nextcloud-Sync)",
                  was="Deine Musikdateien.",
                  macht="Stellt deine Musik wieder her — einzeln oder alle.",
                  beinhaltet="Alle Musikdateien.",
                  tree_key="musik") + \
        daten_row("Bilder", "gesichert (Nextcloud-Sync)",
                  was="Deine Bilder und Fotos.",
                  macht="Stellt deine Bilder wieder her — einzeln oder alle.",
                  beinhaltet="Alle Bilder und Fotos (inkl. Bildschirmfotos, Screenshots).",
                  tree_key="bilder") + \
        daten_row("Videos", "gesichert (Nextcloud-Sync)",
                  was="Deine Videos (inkl. Bildschirmaufnahmen).",
                  macht="Stellt deine Videos wieder her — einzeln oder alle.",
                  beinhaltet="Alle Videodateien (inkl. Bildschirmaufnahmen).",
                  tree_key="videos") + \
        (daten_row("Anwendungen", "gesichert (System-Backup)",
                   was="Deine Startmenü-Einträge (Programme, die im Menü erscheinen).",
                   macht="Stellt die Startmenü-Einträge wieder her.",
                   beinhaltet="Desktop-Einträge in ~/.local/share/applications.",
                   zip_file=sys_zip, zip_paths=["applications/"])
         if sys_zip else daten_row("Anwendungen", "kein System-Backup",
                                   was="Deine Startmenü-Einträge (Programme, die im Menü erscheinen).",
                                   macht="Stellt die Startmenü-Einträge wieder her.",
                                   beinhaltet="Desktop-Einträge in ~/.local/share/applications.")) + \
        daten_row("Werkbank", f"live über Nextcloud-Client · Symlink → {werkbank_link}",
                  was="Dein Arbeitsbereich mit allen Projekten, Mods und Skripten.",
                  macht="Wird live vom Nextcloud-Client synchronisiert — kein Backup nötig.",
                  beinhaltet="Alle Projekte, Mods, Skripte und der hermes-backup-suite-Ordner.") + \
        daten_row("Nextcloud Luzcile", "live synchronisiert (alle Sync-Ziele darunter)",
                  was="Dein Nextcloud-Speicher — die zweite, immer aktuelle Kopie aller Daten.",
                  macht="Wird stündlich synchronisiert; alle Sync-Ziele liegen darunter.",
                  beinhaltet="Alle Sync-Ziele: Amethyst, Prism, Mailcraft, Steam, Obsidian, Dokumente, Config, AppImages, Flatpak-Daten, Schreibtisch, Downloads, Musik, Bilder, Videos.") + \
        daten_row("Nextcloud Zam", "live über Nextcloud-Client (zweite Nextcloud)",
                  was="Ein weiterer Nextcloud-Ordner (eigenes Nextcloud-Konto).",
                  macht="Wird vom Nextcloud-Client selbst synchronisiert — kein separates Backup nötig.",
                  beinhaltet="Inhalte des Nextcloud-Zam-Ordners (Documents, Photos, Rezepte, …).")
    if os.path.isdir(MIRROR_DIR):
        daten += daten_row("Festplatte (2. Platte) → hermes-backup", "Zweitkopie der ZIPs",
                           was="Die zweite Platte mit einer Zweitkopie aller Backup-ZIPs.",
                           macht="Stellt die ZIPs wieder her, falls die erste Platte ausfällt.",
                           beinhaltet="Zweitkopie aller hermes-*.zip.")
    return daten


def pc_tree_html():
    """PC-Baum komplett (13c): Programme + Daten (Wrapper für Kompatibilität)."""
    return (f"""<details class="section" open>
  <summary>🖥️ PC — {html.escape(PC_NAME)} <span class="meta">— Programme frisch installieren, nur Nutzerdaten wiederherstellen</span></summary>
  {explain_box('programme')}
  <div class="tnode" style="padding-left:0">
    <button class="chev" onclick="toggleChildren(this)">▸</button>
    <span class="icon">🧩</span><span class="tname">Programme</span>
    <span class="tmeta">sortiert nach Installationsart — immer neueste Version aus dem Internet</span>
  </div>
  <div class="tchildren" hidden>
{pc_programme_html()}
  </div>
  <div class="tnode" style="padding-left:0">
    <button class="chev" onclick="toggleChildren(this)">▸</button>
    <span class="icon">📁</span><span class="tname">Daten</span>
    <span class="tmeta">Festplatten → Luzcile → Ordner, wie im Dateimanager</span>
  </div>
  <div class="tchildren" hidden>
{pc_daten_html()}
  </div>
</details>""")


def overview_html():
    """Übersicht (17): Dashboard-Karten wie Veeams Overview — Stand aller
    Sicherungen auf einen Blick."""
    def card(icon, title, value, meta, ok, btn=""):
        return f"""<div class="dashcard">
  <div class="dc-head"><span class="icon">{icon}</span><span class="dc-title">{html.escape(title)}</span>
    <span class="badge {'ok' if ok else 'bad'}">{'✓' if ok else '✘'}</span></div>
  <div class="dc-value">{value}</div>
  <div class="dc-meta">{meta}</div>
  {btn}
</div>"""
    cards = ""
    for kind, icon, title in (("hermes", "💾", "Hermes-Backup"),
                              ("webui", "🌐", "WebUI-Backup"),
                              ("system", "⚙️", "System-Backup")):
        items = scan_zips(kind)
        if items:
            cards += card(icon, title, f"{len(items)} Versionen",
                          f"Neueste: {html.escape(items[0]['name'])} · {items[0]['mtime'].strftime('%d.%m.%Y %H:%M')} · {human_size(items[0]['size'])}",
                          True,
                          f'<button class="btn small" onclick="switchView(\'backups\')">Versionen ansehen</button>')
        else:
            cards += card(icon, title, "keine Version", "Noch kein Backup vorhanden.", False)
    present = sum(1 for t in SYNC_TARGETS if os.path.isdir(t["src"]))
    cards += card("☁️", "Nextcloud-Sync", f"{present}/{len(SYNC_TARGETS)} Ziele",
                  "Stündlich mit Änderungsprüfung", present == len(SYNC_TARGETS),
                  '<button class="btn small" onclick="switchView(\'backups\')">Sync-Ziele ansehen</button>')
    n_mirror = 0
    if os.path.isdir(MIRROR_DIR):
        n_mirror = len([f for f in os.listdir(MIRROR_DIR)
                        if f.startswith("hermes-") and f.endswith(".zip")])
    cards += card("💽", "Zweitkopie", f"{n_mirror} ZIPs", f"Zweite Platte: {html.escape(MIRROR_DIR)}",
                  n_mirror > 0)
    sync_status = load_json(SYNC_STATUS_FILE)
    backup_status = load_json(STATUS_FILE)
    cards += card("📊", "Letzte Läufe",
                  f"Backup: {html.escape(str(backup_status.get('status', '—')))}",
                  f"Sync: {html.escape(str(sync_status.get('status', '—')))} · Letzter Erfolg: {fmt_ts(sync_status.get('last_success'))}",
                  True)
    return f"""<h2 class="view-title">📊 Übersicht — PC {html.escape(PC_NAME)}</h2>
  <p class="view-sub">Der Stand aller Sicherungen auf einen Blick — wie Veeams Overview-Dashboard.</p>
  <div class="dashgrid">{cards}</div>
  <div class="quickactions">
    <button class="btn primary" onclick="startJob('/api/check', {{}})">🔍 Alles prüfen</button>
    <button class="btn danger" onclick="startJob('/api/restore-all', {{dry_run: dryRun()}})">↺ Alles wiederherstellen</button>
    <button class="btn" onclick="switchView('programme')">🧩 Programme</button>
    <button class="btn" onclick="switchView('daten')">📁 Daten</button>
  </div>"""


def verlauf_html():
    """Verlauf (17): gespeicherte Job-Protokolle aus ~/.backup-suite-logs/."""
    logdir = os.path.join(HOME, ".backup-suite-logs")
    rows = ""
    if os.path.isdir(logdir):
        files = sorted((f for f in os.listdir(logdir) if f.endswith(".log")),
                       key=lambda f: os.path.getmtime(os.path.join(logdir, f)), reverse=True)
        for name in files[:20]:
            path = os.path.join(logdir, name)
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    lines = fh.read().splitlines()
                preview = "\n".join(lines[-8:])
            except OSError:
                preview = ""
            rows += f"""<div class="row">
  <div class="row-main">
    <span class="fname">📜 {html.escape(name)}</span>
    <span class="fmeta">{datetime.fromtimestamp(os.path.getmtime(path)).strftime('%d.%m.%Y %H:%M')} · {len(lines)} Zeilen · {human_size(os.path.getsize(path))}</span>
  </div>
</div>
<details class="section"><summary>Protokoll ansehen</summary><pre>{html.escape(preview)}</pre></details>"""
    if not rows:
        rows = '<div class="empty">Noch keine Job-Protokolle vorhanden.</div>'
    return f"""<h2 class="view-title">🕘 Verlauf</h2>
  <p class="view-sub">Protokolle aller Wiederherstellungen und Prüfungen (gespeichert in ~/.backup-suite-logs/).</p>
  {rows}"""


def render_html():
    now = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
    quellen = []  # ZIP-/Sync-Sektionen -> Backups-Ansicht (17)

    def zip_section(kind, title, note):
        items = scan_zips(kind)
        rows = ""
        for it in items:
            rows += f"""<div class="row" data-kind="ziprow" data-zip="{html.escape(it['name'], quote=True)}" data-zipkind="{kind}">
  <div class="row-main">
    <span class="fname"><button class="chev" onclick="toggleTree('zip', '{html.escape(it['name'], quote=True)}', '{kind}', '{it['mtime'].strftime('%d.%m.%Y %H:%M')}')">▸</button> {html.escape(it['name'])}</span>
    <span class="fmeta">{it['mtime'].strftime('%d.%m.%Y %H:%M')} · {human_size(it['size'])}</span>
  </div>
</div>
<div class="tree" id="tree-zip-{re.sub(r'[^a-zA-Z0-9]', '_', it['name'])}" hidden></div>"""
        if not rows:
            rows = '<div class="empty">Keine Versionen vorhanden.</div>'
        quellen.append(f"""<details class="section">
  <summary>{title} <span class="meta">— {len(items)} Versionen · {note}</span>
  <span class="badge {'ok' if items else 'bad'}">{'✓ vorhanden' if items else '✘ fehlt'}</span></summary>
  {explain_box(kind)}
  {rows}
</details>""")

    zip_section("hermes", "💾 Hermes-Backup", "Konfiguration, Skills, Sessions, TencentDB")
    zip_section("webui", "🌐 WebUI-Backup", "hermes-webui Quellcode + Config")
    zip_section("system", "⚙️ System-Backup", "Units, Skripte, Patches, SSH, Browser, Listen")

    cat_html = ""
    for cat in SYNC_CATEGORIES:
        members = []
        for key in cat["members"]:
            t = TARGET_BY_KEY[key]
            exists = os.path.isdir(t["src"])
            members.append(f"""<div class="row" data-kind="sync" data-key="{t['key']}">
  <div class="row-main">
    <span class="fname"><button class="chev" onclick="toggleTree('sync', '{t['key']}')">▸</button> {html.escape(t['name'])}</span>
    <span class="fmeta">{html.escape(t['desc'])} · {disk_size(t['src']) if exists else 'fehlt'}</span>
    {desc3_html(t.get('was'), t.get('macht'), t.get('beinhaltet'))}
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
    quellen.append(f"""<details class="section">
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
    quellen.append(f"""<details class="section">
  <summary>💽 Zweitkopie (2. Platte) <span class="meta">— {n_mirror} ZIPs · Status: {html.escape(str(mirror.get('status', '—')))} · Letzter Erfolg: {fmt_ts(mirror.get('last_success'))}</span></summary>
  {explain_box('mirror')}
  <div class="row"><div class="row-main">
    <span class="fname">{html.escape(MIRROR_DIR)}</span>
    <span class="fmeta">Dauer des letzten Laufs: {fmt_duration(mirror.get('duration_seconds'))}</span>
  </div></div>
</details>""")
    return PAGE_TEMPLATE.format(
        now=now, port=PORT,
        view_overview=overview_html(),
        view_programme=(f'<h2 class="view-title">🧩 Programme — PC {html.escape(PC_NAME)}</h2>'
                        '<p class="view-sub">Sortiert nach Installationsart — immer neueste Version aus dem Internet. Klicke auf ein Programm für das Menü oben.</p>'
                        + pc_programme_html()),
        view_daten=(f'<h2 class="view-title">📁 Daten — PC {html.escape(PC_NAME)}</h2>'
                    '<p class="view-sub">Ordner wie im Dateimanager — mit Datei-Listen zum Einzel-Restore.</p>'
                    + pc_daten_html()),
        view_backups="\n".join(quellen),
        view_verlauf=verlauf_html(),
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