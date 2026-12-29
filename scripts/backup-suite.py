#!/usr/bin/env python3
"""
Backup Suite — eigenständiges Backup-Programm für diesen PC.

Zentrale Ansicht aller Sicherungen (aufklappbar je Backup-Art), Detailansicht
mit Inhalt/Umfang, Prüfung aller Quellen und Wiederherstellung — komplett
ohne Hermes. `hermes import` wird nur als letzter Schritt genutzt, falls die
Hermes-Binary vorhanden ist.

Endpoints:
  GET  /            Dashboard (Live-Scan aller Sicherungsquellen)
  GET  /api/ping    Health-Check
  GET  /api/job     Status des laufenden Jobs (Prüfung/Restore)
  GET  /api/detail  Detailansicht: kind=zip&file=... oder kind=sync&target=...
  POST /api/check   Alle Quellen prüfen (Job mit Live-Log)
  POST /api/restore-all  Alles wiederherstellen (Job; {"dry_run": true} möglich)
  POST /api/restore      Einzelnes hermes-backup-*.zip wiederherstellen
  POST /api/restore-zip  Einzelnes hermes-webui-/hermes-system-*.zip
  POST /api/restore-sync Einzelnes Nextcloud-Sync-Ziel zurückspielen

Sicherheit: Bindung nur an 127.0.0.1 — keine Netzwerk-Zugriffe von außen,
deshalb keine Authentifizierung. Dateinamen werden strikt gegen die
ZIP-Muster validiert; Sync-Ziele kommen aus einer festen Tabelle.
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
     "src": os.path.join(NC, "amethyst", "config"),
     "dst": os.path.join(HOME, ".config", "AmethystModManager"), "flags": ["--delete"]},
    {"key": "amethyst-share", "name": "Amethyst-Share",
     "src": os.path.join(NC, "amethyst", "share"),
     "dst": os.path.join(HOME, ".local", "share", "AmethystModManager"), "flags": ["--delete"]},
    {"key": "amethyst-flatpak", "name": "Amethyst-Flatpak-Daten",
     "src": os.path.join(NC, "amethyst", "flatpak-data"),
     "dst": os.path.join(HOME, ".var", "app", "io.github.Amethyst.ModManager", "data"),
     "flags": ["--delete", "--exclude", "cache/"]},
    {"key": "games", "name": "Amethyst Games (Profile + aktive Mods)",
     "src": os.path.join(NC, "amethyst", "games"),
     "dst": os.path.join(HOME, "Games", "Amethyst"), "flags": ["--delete"]},
    {"key": "prism", "name": "Prism Launcher (Minecraft-Instanzen)",
     "src": os.path.join(NC, "prism-launcher", "data"),
     "dst": os.path.join(HOME, ".var", "app", "org.prismlauncher.PrismLauncher", "data"),
     "flags": ["--delete"]},
    {"key": "mailcraft-files", "name": "Mailcraft (Konto-Dateien)",
     "src": os.path.join(NC, "mailcraft", "files"),
     "dst": os.path.join(HOME, "Dokumente", "MailCraft Files"), "flags": ["--delete"]},
    {"key": "mailcraft-share", "name": "Mailcraft (Share)",
     "src": os.path.join(NC, "mailcraft", "share"),
     "dst": os.path.join(HOME, ".local", "share", "mailcraft"), "flags": ["--delete"]},
    {"key": "steam", "name": "Steam-Userdata",
     "src": os.path.join(NC, "steam", "userdata"),
     "dst": os.path.join(HOME, ".local", "share", "Steam", "userdata"), "flags": []},
    {"key": "obsidian-vault", "name": "Obsidian-Vault",
     "src": os.path.join(NC, "obsidian-vault"),
     "dst": os.path.join(HOME, "Dokumente", "obsidian", "Torbens-Vault"), "flags": ["--delete"]},
    {"key": "dokumente", "name": "Dokumente",
     "src": os.path.join(NC, "dokumente"),
     "dst": os.path.join(HOME, "Dokumente"),
     "flags": ["--delete", "--exclude", "MailCraft Files/"]},
    {"key": "config", "name": "App-Configs (~/.config)",
     "src": os.path.join(NC, "config"),
     "dst": os.path.join(HOME, ".config"), "flags": []},
    {"key": "flatpak-data", "name": "Flatpak-Daten (alle Apps)",
     "src": os.path.join(NC, "flatpak-data"),
     "dst": os.path.join(HOME, ".var", "app"), "flags": ["SPECIAL"]},
]
TARGET_BY_KEY = {t["key"]: t for t in SYNC_TARGETS}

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


def sample_files(path, limit=30):
    out, depth = [], 0
    for root, dirs, files in os.walk(path):
        depth = root[len(path):].count(os.sep)
        if depth > 3:
            dirs[:] = []
            continue
        for f in sorted(files):
            out.append(os.path.relpath(os.path.join(root, f), path))
            if len(out) >= limit:
                return out
    return out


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


# ---------- Job-System ----------

def _append_line(text):
    with _job_lock:
        _job["lines"].append(text)
        del _job["lines"][:-500]


def job_note(msg):
    _append_line(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")


def run_cmd_stream(cmd, dry_run=False):
    if dry_run:
        job_note(f"DRY-RUN: würde ausführen: {' '.join(cmd)}")
        return 0
    job_note("» " + " ".join(cmd))
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    if proc.stdout is not None:
        for line in proc.stdout:
            _append_line(line.rstrip())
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
    if os.path.isdir(MIRROR_DIR):
        n = len([f for f in os.listdir(MIRROR_DIR) if f.startswith("hermes-") and f.endswith(".zip")])
        job_note(f"OK: Zweitkopie: {n} ZIPs auf der zweiten Platte")
    else:
        job_note("HINWEIS: Zweite Platte nicht gemountet — Zweitkopie nicht prüfbar")
    job_note(f"=== Prüfung {'bestanden' if ok else 'mit Fehlern'} ===")
    notify("Backup Suite", f"Prüfung {'bestanden' if ok else 'mit Fehlern'}")
    return ok


# ---------- Wiederherstellung ----------

def restore_sync_target(t, dry_run=False):
    job_note(f"— {t['name']}: {t['src']} → {t['dst']}")
    if t["flags"] == ["SPECIAL"]:
        return restore_flatpak_data(dry_run)
    if not os.path.isdir(t["src"]):
        job_note(f"  übersprungen: Quelle fehlt ({t['src']})")
        return True
    os.makedirs(t["dst"], exist_ok=True)
    return run_cmd_stream(["rsync", "-a", "--progress", *t["flags"],
                           t["src"] + "/", t["dst"] + "/"], dry_run) == 0


def restore_flatpak_data(dry_run=False):
    src = os.path.join(NC, "flatpak-data")
    if not os.path.isdir(src):
        job_note("  übersprungen: Flatpak-Kopie fehlt")
        return True
    try:
        installed = set(subprocess.run(
            ["flatpak", "list", "--app", "--columns=application"],
            capture_output=True, text=True, timeout=30).stdout.split())
    except Exception:
        installed = None
    all_ok = True
    for app in sorted(os.listdir(src)):
        app_dir = os.path.join(src, app)
        if not os.path.isdir(app_dir):
            continue
        count = file_count(app_dir)
        local = os.path.join(HOME, ".var", "app", app)
        local_exists = os.path.isdir(local) and bool(os.listdir(local))
        if not count:
            job_note(f"  skip: {app} (Backup leer)")
        elif installed is not None and app not in installed:
            job_note(f"  skip: {app} (Flatpak nicht installiert)")
        elif local_exists:
            job_note(f"  WARNUNG: {app} — lokale Daten vorhanden, nicht überschrieben")
        else:
            job_note(f"  restore: {app}")
            if run_cmd_stream(["rsync", "-a", "--progress", app_dir + "/", local + "/"],
                              dry_run) != 0:
                all_ok = False
    return all_ok


def restore_system_zip(path, dry_run=False):
    job_note(f"— System-ZIP: {os.path.basename(path)}")
    stage = tempfile.mkdtemp(prefix="backup-suite-restore-")
    try:
        if run_cmd_stream(["unzip", "-o", "-q", path, "-d", stage], dry_run) != 0:
            return False
        plan = [
            ("systemd-user", os.path.join(HOME, ".config", "systemd", "user")),
            ("scripts", HOME),
            ("local-bin", os.path.join(HOME, ".local", "bin")),
            ("configs/lsfg-vk", os.path.join(HOME, ".config", "lsfg-vk")),
            ("configs/liquidframes", os.path.join(HOME, ".config", "liquidframes")),
            ("applications", os.path.join(HOME, ".local", "share", "applications")),
            ("ssh", os.path.join(HOME, ".ssh")),
            ("kde", os.path.join(HOME, ".config")),
            ("nextcloud-client", os.path.join(HOME, ".config", "Nextcloud")),
            ("obsidian", os.path.join(HOME, ".var", "app", "md.obsidian.Obsidian", "config", "obsidian")),
        ]
        for rel, dst in plan:
            s = os.path.join(stage, rel)
            if os.path.isdir(s):
                job_note(f"  {rel} → {dst}")
                if not dry_run:
                    shutil.copytree(s, dst, dirs_exist_ok=True)
        if not dry_run and os.path.isfile(os.path.join(HOME, ".ssh", "id_ed25519")):
            os.chmod(os.path.join(HOME, ".ssh", "id_ed25519"), 0o600)
        if os.path.isfile(os.path.join(stage, "secrets", "hermes.env")):
            job_note("  secrets/hermes.env → ~/.hermes/.env")
            if not dry_run:
                os.makedirs(os.path.join(HOME, ".hermes"), exist_ok=True)
                shutil.copy2(os.path.join(stage, "secrets", "hermes.env"),
                             os.path.join(HOME, ".hermes", ".env"))
        browser = os.path.join(stage, "browser")
        if os.path.isdir(browser):
            for prof in sorted(os.listdir(browser)):
                dst = os.path.join(HOME, ".mozilla", "firefox", prof)
                job_note(f"  browser/{prof} → {dst}")
                if not dry_run:
                    shutil.copytree(os.path.join(browser, prof), dst, dirs_exist_ok=True)
        if os.path.isdir(MEMORYCORE_DIR):
            if os.path.isfile(os.path.join(stage, "tdai-gateway.yaml")):
                job_note("  tdai-gateway.yaml → MemoryCore")
                if not dry_run:
                    shutil.copy2(os.path.join(stage, "tdai-gateway.yaml"),
                                 os.path.join(MEMORYCORE_DIR, "tdai-gateway.yaml"))
            mc = os.path.join(stage, "memorycore-local")
            if os.path.isdir(mc):
                job_note("  memorycore-local → MemoryCore")
                if not dry_run:
                    shutil.copytree(mc, MEMORYCORE_DIR, dirs_exist_ok=True)
        if not dry_run:
            subprocess.run(["systemctl", "--user", "daemon-reload"],
                           capture_output=True, timeout=30)
        return True
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def restore_webui_zip(path, dry_run=False):
    job_note(f"— WebUI-ZIP: {os.path.basename(path)}")
    return run_cmd_stream(["unzip", "-o", "-q", path, "-d", HOME], dry_run) == 0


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
        elif route in ("/", "/index.html"):
            self._send(200, render_html())
        else:
            self._send(404, "Nicht gefunden", "text/plain; charset=utf-8")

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
                    self._json(200, {
                        "kind": "zip", "type": key, "name": name,
                        "size": st.st_size, "human": human_size(st.st_size),
                        "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%d.%m.%Y %H:%M"),
                        "integrity": ok, "count": len(entries),
                        "uncompressed": total, "entries": entries[:300]})
                    return
            self._json(400, {"error": "Unzulässiger Dateiname"})
            return
        if kind == "sync":
            t = TARGET_BY_KEY.get(qs.get("target", [""])[0])
            if not t:
                self._json(400, {"error": "Unbekanntes Ziel"})
                return
            newest = newest_mtime(t["src"]) if os.path.isdir(t["src"]) else None
            self._json(200, {
                "kind": "sync", "name": t["name"], "source": t["src"], "dest": t["dst"],
                "exists": os.path.isdir(t["src"]),
                "size": disk_size(t["src"]) if os.path.isdir(t["src"]) else "—",
                "count": file_count(t["src"]) if os.path.isdir(t["src"]) else None,
                "newest": newest.strftime("%d.%m.%Y %H:%M") if newest else "—",
                "sample": sample_files(t["src"]) if os.path.isdir(t["src"]) else []})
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
        elif route == "/api/restore-sync":
            t = TARGET_BY_KEY.get(str(payload.get("target", "")))
            if not t:
                self._json(400, {"error": "Unbekanntes Ziel"})
                return
            self._start_job("Restore", t["name"],
                            lambda d: restore_sync_target(t, d), dry_run)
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
         background: #14161a; color: #e8eaed; }}
  header h1 {{ margin: 0 0 4px; font-size: 22px; }}
  header .sub {{ color: #9aa0a6; font-size: 13px; margin-bottom: 16px; }}
  .actions {{ display: flex; gap: 10px; align-items: center; margin-bottom: 20px;
              flex-wrap: wrap; }}
  .btn {{ background: #1e2126; color: #e8eaed; border: 1px solid #2c313a;
         border-radius: 8px; padding: 9px 16px; font-size: 14px; font-weight: 600;
         cursor: pointer; }}
  .btn:hover:not(:disabled) {{ border-color: #9aa0a6; }}
  .btn.primary {{ background: #2d5a3d; border-color: #3d7a52; }}
  .btn.danger {{ background: #5a2d2d; border-color: #7a3d3d; }}
  .btn:disabled {{ opacity: .45; cursor: not-allowed; }}
  .btn.small {{ padding: 5px 10px; font-size: 12px; }}
  details.section {{ background: #1e2126; border: 1px solid #2c313a;
                    border-radius: 10px; margin-bottom: 12px; padding: 12px 16px; }}
  details.section > summary {{ cursor: pointer; font-weight: 600; font-size: 15px; }}
  details.section > summary .meta {{ color: #9aa0a6; font-weight: 400; font-size: 12px; }}
  .row {{ display: flex; align-items: center; justify-content: space-between;
         gap: 12px; padding: 8px 0; border-top: 1px solid #2c313a; }}
  .row-main {{ display: flex; flex-direction: column; min-width: 0; }}
  .fname {{ font-weight: 600; font-size: 14px; word-break: break-all; }}
  .fmeta {{ color: #9aa0a6; font-size: 12px; margin-top: 2px; }}
  .row-btns {{ display: flex; gap: 8px; flex-shrink: 0; }}
  #detail {{ background: #1e2126; border: 1px solid #2c313a; border-radius: 10px;
            padding: 14px 16px; margin-bottom: 12px; }}
  #detail h3 {{ margin: 0 0 8px; font-size: 15px; }}
  #detail pre {{ background: #0d0f12; border: 1px solid #2c313a; border-radius: 8px;
                padding: 12px; font-size: 12px; max-height: 320px; overflow-y: auto;
                white-space: pre-wrap; word-break: break-all; margin: 0; }}
  #jobsec pre {{ background: #0d0f12; border: 1px solid #2c313a;
                border-radius: 10px; padding: 14px; font-size: 12px;
                line-height: 1.5; max-height: 420px; overflow-y: auto;
                white-space: pre-wrap; word-break: break-all; }}
  #jobstate.ok {{ color: #6fd08c; }}
  #jobstate.bad {{ color: #f28b82; }}
  .empty {{ color: #9aa0a6; padding: 8px 0; }}
  footer {{ color: #9aa0a6; font-size: 12px; margin-top: 28px;
           border-top: 1px solid #2c313a; padding-top: 12px; }}
</style>
</head>
<body>
<header>
  <h1>🛡️ Backup Suite</h1>
  <div class="sub">Alle Sicherungen dieses PCs — Prüfung &amp; Wiederherstellung ohne Hermes · {now}</div>
</header>

<div class="actions">
  <button class="btn primary" onclick="startJob('/api/check', {{}})">🔍 Prüfen</button>
  <button class="btn danger" onclick="startJob('/api/restore-all', {{dry_run: dryRun()}})">↺ Alles wiederherstellen</button>
  <label><input type="checkbox" id="dryrun"> Trockenlauf (nur anzeigen)</label>
</div>

<div id="detail" hidden></div>

<section id="jobsec" hidden>
  <h2>Job: <span id="jobtarget"></span> — <span id="jobstate">läuft…</span></h2>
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
  $("console").textContent = (j.lines || []).join("\\n");
  $("console").scrollTop = $("console").scrollHeight;
  if (j.running) return;
  if (timer) {{ clearInterval(timer); timer = null; }}
  finish(j.ok === true);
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

async function showDetail(kind, key) {{
  const q = kind === "zip" ? "kind=zip&file=" + encodeURIComponent(key)
                           : "kind=sync&target=" + encodeURIComponent(key);
  const d = $("detail");
  d.hidden = false;
  d.innerHTML = "<h3>Lade…</h3>";
  let j;
  try {{ j = await (await fetch("/api/detail?" + q)).json(); }}
  catch (e) {{ d.innerHTML = "<h3>Fehler</h3><pre>" + e + "</pre>"; return; }}
  if (j.error) {{ d.innerHTML = "<h3>Fehler</h3><pre>" + j.error + "</pre>"; return; }}
  let head = "";
  if (j.kind === "zip") {{
    head = j.name + " · " + j.human + " · " + j.mtime + " · " +
           j.count + " Dateien · entpackt " + (j.uncompressed / 1048576).toFixed(0) + " MB · " +
           (j.integrity ? "Integrität OK" : "INTEGRITÄT FEHLER");
    const body = j.entries.map(e => e[0] + "  (" + e[1] + " Bytes)").join("\\n");
    d.innerHTML = "<h3>" + head + "</h3><pre>" + body + "</pre>";
  }} else {{
    head = j.name + " · " + j.size + " · " + (j.count ?? "—") + " Dateien · neueste: " + j.newest;
    const body = "Quelle: " + j.source + "\\nZiel: " + j.dest +
                 "\\n\\nStichprobe:\\n" + (j.sample || []).join("\\n");
    d.innerHTML = "<h3>" + head + "</h3><pre>" + body + "</pre>";
  }}
}}
</script>
</body>
</html>
"""


def render_html():
    now = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
    sections = []

    def zip_section(kind, title, note):
        items = scan_zips(kind)
        rows = ""
        for it in items:
            rows += f"""<div class="row">
  <div class="row-main">
    <span class="fname">{html.escape(it['name'])}</span>
    <span class="fmeta">{it['mtime'].strftime('%d.%m.%Y %H:%M')} · {human_size(it['size'])}</span>
  </div>
  <div class="row-btns">
    <button class="btn small" onclick="showDetail('zip', '{html.escape(it['name'], quote=True)}')">Inhalt</button>
    <button class="btn small" onclick="startJob('{restore_url(kind)}', {{file: '{html.escape(it['name'], quote=True)}', dry_run: dryRun()}})">Wiederherstellen</button>
  </div>
</div>"""
        if not rows:
            rows = '<div class="empty">Keine Versionen vorhanden.</div>'
        sections.append(f"""<details class="section">
  <summary>{title} <span class="meta">— {len(items)} Versionen · {note}</span></summary>
  {rows}
</details>""")

    def restore_url(kind):
        return "/api/restore" if kind == "hermes" else "/api/restore-zip"

    zip_section("hermes", "💾 Hermes-Backup", "Konfiguration, Skills, Sessions, TencentDB")
    zip_section("webui", "🌐 WebUI-Backup", "hermes-webui Quellcode + Config")
    zip_section("system", "⚙️ System-Backup", "Units, Skripte, Patches, SSH, Browser, Listen")

    rows = ""
    for t in SYNC_TARGETS:
        exists = os.path.isdir(t["src"])
        rows += f"""<div class="row">
  <div class="row-main">
    <span class="fname">{html.escape(t['name'])}</span>
    <span class="fmeta">{disk_size(t['src']) if exists else 'fehlt'} · {html.escape(t['src'])}</span>
  </div>
  <div class="row-btns">
    <button class="btn small" onclick="showDetail('sync', '{t['key']}')">Inhalt</button>
    <button class="btn small" onclick="startJob('/api/restore-sync', {{target: '{t['key']}', dry_run: dryRun()}})">Wiederherstellen</button>
  </div>
</div>"""
    sections.append(f"""<details class="section">
  <summary>☁️ Nextcloud-Sync <span class="meta">— {len(SYNC_TARGETS)} Ziele, stündlich mit Änderungsprüfung</span></summary>
  {rows}
</details>""")

    mirror = load_json(MIRROR_STATUS_FILE)
    n_mirror = 0
    if os.path.isdir(MIRROR_DIR):
        n_mirror = len([f for f in os.listdir(MIRROR_DIR)
                        if f.startswith("hermes-") and f.endswith(".zip")])
    sections.append(f"""<details class="section">
  <summary>💽 Zweitkopie (2. Platte) <span class="meta">— {n_mirror} ZIPs · Status: {html.escape(str(mirror.get('status', '—')))} · Letzter Erfolg: {fmt_ts(mirror.get('last_success'))}</span></summary>
  <div class="row"><div class="row-main">
    <span class="fname">{html.escape(MIRROR_DIR)}</span>
    <span class="fmeta">Dauer des letzten Laufs: {fmt_duration(mirror.get('duration_seconds'))}</span>
  </div></div>
</details>""")

    return PAGE_TEMPLATE.format(
        now=now, sections="\n".join(sections), port=PORT,
        backup_dir=html.escape(BACKUP_DIR))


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