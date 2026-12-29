#!/usr/bin/env python3
"""
Hermes Backup Web-Dashboard
===========================

Lokaler Web-Server (nur 127.0.0.1:8789) mit Live-Übersicht über alle
Hermes-Backups und einem Restore-Button pro Backup.

Endpoints:
  GET  /            Dashboard (Live-Scan des Backup-Ordners)
  GET  /api/ping    Health-Check für den Launcher
  GET  /api/job     Status des laufenden Restore-Jobs (JSON)
  POST /api/restore {"file": "hermes-backup-DD.MM.YYYY_HH:MM.zip"}

Restore-Ablauf (pro Backup):
  1. Sicherheits-Snapshot: aktuelle ~/.hermes/state.db wird kopiert
     (Rollback-Möglichkeit, auch gegen ein fehlerhaftes Backup)
  2. hermes import <zip> --force
  3. hermes gateway restart

Sicherheit: Der Server bindet ausschließlich an 127.0.0.1 — keine
Netzwerk-Zugriffe von außen, deshalb auch keine Authentifizierung.
Restore-Buttons sind nur für Dateinamen erlaubt, die exakt dem
Muster hermes-backup-DD.MM.YYYY_HH:MM.zip im Backup-Ordner
entsprechen (kein Pfad-Injection möglich); jede ZIP wird vorher
auf Integrität geprüft.
"""
import html
import json
import os
import re
import shutil
import subprocess
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

BACKUP_DIR = os.path.expanduser("~/Nextcloud Luzcile/hermes")
STATUS_FILE = os.path.expanduser("~/.hermes-backup-status.json")
STATE_DB = os.path.expanduser("~/.hermes/state.db")
SNAPSHOT_DIR = os.path.expanduser("~/.hermes/pre-restore-snapshots")
MAX_BACKUPS = 14
PORT = 8789
ZIP_RE = re.compile(r"^hermes-backup-\d{2}\.\d{2}\.\d{4}_\d{2}:\d{2}\.zip$")

_job = {"running": False, "target": None, "lines": [], "done": None, "ok": None}
_job_lock = threading.Lock()


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{int(n)} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def zip_ok(path: str) -> bool:
    """Integritätsprüfung: ZIP-Zentralverzeichnis lesbar?"""
    r = subprocess.run(["unzip", "-l", path], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
    return r.returncode == 0


def scan_backups():
    """Echter Platten-Scan: nur was physisch im Backup-Ordner liegt.

    Bewusst unabhängig von ~/.hermes-backup-status.json — das Dashboard
    kann so niemals mehr Backups anzeigen als tatsächlich auf der Platte
    sind (Gegenprüfung, siehe README 'Design-Prinzipien').
    """
    items = []
    try:
        for name in os.listdir(BACKUP_DIR):
            if not ZIP_RE.match(name):
                continue
            p = os.path.join(BACKUP_DIR, name)
            try:
                st = os.stat(p)
            except OSError:
                continue
            items.append({"file": name, "path": p, "size": st.st_size,
                          "mtime": datetime.fromtimestamp(st.st_mtime)})
    except FileNotFoundError:
        pass
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items[:MAX_BACKUPS]


def load_status():
    try:
        with open(STATUS_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


SYNC_STATUS_FILE = os.path.expanduser("~/.werkbank-sync-status.json")
MIRROR_STATUS_FILE = os.path.expanduser("~/.hermes-zip-mirror-status.json")
WERKBANK_DIR = os.path.expanduser("~/Nextcloud Luzcile/Werkbank")
AMETHYST_DIR = os.path.expanduser("~/Nextcloud Luzcile/amethyst")


def load_sync_status():
    try:
        with open(SYNC_STATUS_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def load_mirror_status():
    try:
        with open(MIRROR_STATUS_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def scan_zip_kind(prefix: str):
    """(Anzahl, neueste mtime) der ZIPs mit Prefix auf der Platte."""
    items = []
    try:
        for name in os.listdir(BACKUP_DIR):
            if name.startswith(prefix) and name.endswith(".zip"):
                try:
                    items.append(os.stat(os.path.join(BACKUP_DIR, name)).st_mtime)
                except OSError:
                    pass
    except FileNotFoundError:
        pass
    return len(items), (datetime.fromtimestamp(max(items)) if items else None)


def fmt_duration(sec):
    try:
        sec = int(sec)
    except (TypeError, ValueError):
        return "—"
    return f"{sec} s" if sec < 60 else f"{sec // 60}:{sec % 60:02d} min"


def running_text(data):
    """'läuft seit X · Phase' (+ ETA-Schätzung aus der letzten Dauer)."""
    if data.get("status") != "running":
        return "—"
    try:
        elapsed = int((datetime.now() - datetime.fromisoformat(
            str(data.get("started_at", "")).replace("Z", "+00:00"))).total_seconds())
    except (ValueError, TypeError):
        elapsed = None
    text = f"läuft seit {fmt_duration(elapsed)}"
    if data.get("phase"):
        text += f" · {data['phase']}"
    if elapsed is not None and data.get("duration_seconds"):
        text += f" · geschätzt fertig in ~{fmt_duration(max(0, int(data['duration_seconds']) - elapsed))}"
    return text


def disk_size(path: str) -> str:
    try:
        r = subprocess.run(["du", "-sh", path], capture_output=True, text=True,
                           timeout=30)
        if r.returncode == 0:
            return r.stdout.split()[0]
    except Exception:
        pass
    return "—"


def _append_line(text: str):
    with _job_lock:
        _job["lines"].append(text)
        del _job["lines"][:-400]


def job_note(msg: str):
    stamp = datetime.now().strftime("%H:%M:%S")
    _append_line(f"[{stamp}] {msg}")


def run_cmd_stream(cmd):
    """Kommando ausführen, Ausgabe zeilenweise ins Job-Log. Gibt Exit-Code zurück."""
    job_note("» " + " ".join(cmd))
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, bufsize=1)
    if proc.stdout is not None:
        for line in proc.stdout:
            _append_line(line.rstrip())
    return proc.wait()


def restore_worker(path: str, name: str):
    ok = False
    try:
        job_note(f"=== Restore gestartet: {name} ===")
        # 1) Sicherheits-Snapshot der aktuellen state.db
        if os.path.exists(STATE_DB):
            os.makedirs(SNAPSHOT_DIR, exist_ok=True)
            snap = os.path.join(
                SNAPSHOT_DIR,
                "state.db.pre-restore-" + datetime.now().strftime("%d.%m.%Y_%H-%M-%S"))
            job_note(f"Sicherheits-Snapshot: {STATE_DB} -> {snap}")
            shutil.copy2(STATE_DB, snap)
            job_note("Snapshot angelegt — Rollback damit möglich.")
        else:
            job_note("Keine state.db unter ~/.hermes gefunden — Snapshot übersprungen.")
        # 2) Import
        rc = run_cmd_stream(["hermes", "import", path, "--force"])
        if rc != 0:
            job_note(f"FEHLER: 'hermes import' endete mit Exit-Code {rc} — "
                     "Gateway-Neustart übersprungen.")
            return
        job_note("Import abgeschlossen.")
        # 3) Gateway-Neustart
        rc = run_cmd_stream(["hermes", "gateway", "restart"])
        if rc != 0:
            job_note(f"WARNUNG: 'hermes gateway restart' endete mit Exit-Code {rc}.")
        else:
            job_note("Gateway neu gestartet.")
        job_note(f"=== Restore abgeschlossen: {name} ===")
        ok = True
    except Exception as exc:  # noqa: BLE001 — everything must land in the job log
        job_note(f"FEHLER: {exc}")
    finally:
        with _job_lock:
            _job["running"] = False
            _job["done"] = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
            _job["ok"] = ok


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body, ctype: str = "text/html; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code: int, obj):
        self._send(code, json.dumps(obj), "application/json; charset=utf-8")

    def do_GET(self):
        route = urlparse(self.path).path
        if route == "/api/ping":
            self._send(200, "pong", "text/plain; charset=utf-8")
        elif route == "/api/job":
            with _job_lock:
                self._json(200, dict(_job))
        elif route in ("/", "/index.html"):
            self._send(200, render_html())
        else:
            self._send(404, "Nicht gefunden", "text/plain; charset=utf-8")

    def do_POST(self):
        if urlparse(self.path).path != "/api/restore":
            self._send(404, "{}", "application/json; charset=utf-8")
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(length) or b"{}")
            name = str(payload.get("file", ""))
        except Exception:
            self._json(400, {"error": "Ungültige Anfrage"})
            return
        # Strikte Validierung: exakt das Naming-Muster, nur im Backup-Ordner
        if not ZIP_RE.match(name):
            self._json(400, {"error": f"Unzulässiger Dateiname: {name!r}"})
            return
        path = os.path.join(BACKUP_DIR, name)
        if not os.path.isfile(path):
            self._json(404, {"error": "Backup-Datei nicht gefunden"})
            return
        if not zip_ok(path):
            self._json(400, {"error": "ZIP-Integritätsprüfung fehlgeschlagen"})
            return
        with _job_lock:
            if _job["running"]:
                self._json(409, {"error": "Es läuft bereits ein Restore"})
                return
            _job.update(running=True, target=name, lines=[], done=None, ok=None)
        threading.Thread(target=restore_worker, args=(path, name),
                         daemon=True).start()
        self._json(202, {"started": name})

    def log_message(self, *args):  # ruhig halten; Launcher loggt nach Datei
        pass


PAGE_TEMPLATE = """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Hermes Backup Dashboard</title>
<style>
  :root {{ color-scheme: dark; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; padding: 24px; font-family: system-ui, sans-serif;
         background: #14161a; color: #e8eaed; }}
  header h1 {{ margin: 0 0 4px; font-size: 22px; }}
  header .sub {{ color: #9aa0a6; font-size: 13px; margin-bottom: 20px; }}
  .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
           gap: 12px; margin-bottom: 24px; }}
  .card {{ background: #1e2126; border: 1px solid #2c313a; border-radius: 10px;
          padding: 14px 16px; }}
  .card .k {{ color: #9aa0a6; font-size: 12px; text-transform: uppercase;
             letter-spacing: .04em; }}
  .card .v {{ font-size: 18px; font-weight: 600; margin-top: 4px;
             word-break: break-all; }}
  h2 {{ font-size: 16px; margin: 24px 0 10px; }}
  .row {{ display: flex; align-items: center; justify-content: space-between;
         gap: 12px; background: #1e2126; border: 1px solid #2c313a;
         border-radius: 10px; padding: 10px 14px; margin-bottom: 8px; }}
  .row-main {{ display: flex; flex-direction: column; min-width: 0; }}
  .fname {{ font-weight: 600; font-size: 14px; word-break: break-all; }}
  .fmeta {{ color: #9aa0a6; font-size: 12px; margin-top: 2px; }}
  .btn-restore {{ flex-shrink: 0; background: #2d5a3d; color: #e8eaed;
                 border: 1px solid #3d7a52; border-radius: 8px;
                 padding: 8px 14px; font-size: 13px; font-weight: 600;
                 cursor: pointer; }}
  .btn-restore:hover:not(:disabled) {{ background: #3a7350; }}
  .btn-restore:disabled {{ opacity: .45; cursor: not-allowed; }}
  .empty {{ color: #9aa0a6; }}
  #jobsec pre {{ background: #0d0f12; border: 1px solid #2c313a;
                border-radius: 10px; padding: 14px; font-size: 12px;
                line-height: 1.5; max-height: 420px; overflow-y: auto;
                white-space: pre-wrap; word-break: break-all; }}
  #jobstate.ok {{ color: #6fd08c; }}
  #jobstate.bad {{ color: #f28b82; }}
  footer {{ color: #9aa0a6; font-size: 12px; margin-top: 28px;
           border-top: 1px solid #2c313a; padding-top: 12px; }}
  .btn-reload {{ background: none; border: 1px solid #2c313a; color: #9aa0a6;
                border-radius: 6px; padding: 2px 8px; font-size: 12px;
                cursor: pointer; }}
  .btn-reload:hover {{ color: #e8eaed; border-color: #9aa0a6; }}
</style>
</head>
<body>
<header>
  <h1>💾 Hermes Backup Dashboard</h1>
  <div class="sub">Live-Scan des Backup-Ordners · {now} ·
    <button class="btn-reload" onclick="location.reload()">⟳ Aktualisieren</button>
  </div>
</header>

<section class="cards">
  <div class="card"><div class="k">Backups auf der Platte</div>
    <div class="v">{count}</div></div>
  <div class="card"><div class="k">Letzter Erfolg</div>
    <div class="v">{last_success}</div></div>
  <div class="card"><div class="k">Letzter Status</div>
    <div class="v">{status}</div></div>
  <div class="card"><div class="k">Max. Versionen</div>
    <div class="v">{max_backups}</div></div>
  <div class="card"><div class="k">Werkbank-Sync (Nextcloud)</div>
    <div class="v">{sync_last}</div></div>
  <div class="card"><div class="k">Werkbank-Kopie</div>
    <div class="v">{werkbank_size}</div></div>
  <div class="card"><div class="k">Amethyst-Kopie</div>
    <div class="v">{amethyst_size}</div></div>
</section>

<section>
  <h2>Backup Suite — alle Sicherungen &amp; Syncs</h2>
  <div id="suite">{suite_rows}</div>
</section>

<section>
  <h2>Backups (neueste zuerst)</h2>
  <div id="rows">{rows}</div>
</section>

<section id="jobsec" hidden>
  <h2>Restore-Job: <span id="jobtarget"></span> — <span id="jobstate">läuft…</span></h2>
  <pre id="console"></pre>
</section>

<footer>
  Server läuft nur lokal auf 127.0.0.1:{port} ·
  Restore = Sicherheits-Snapshot der state.db + <code>hermes import --force</code> + Gateway-Neustart ·
  Backups: {backup_dir}
</footer>

<script>
let timer = null;
const $ = (id) => document.getElementById(id);

async function restore(btn) {{
  const name = btn.dataset.file;
  const proceed = confirm(
    "VOLLSTÄNDIGE Wiederherstellung aus Backup:\\n\\n" + name + "\\n\\n" +
    "• Alle aktuellen Hermes-Daten werden durch den Backup-Stand ersetzt\\n" +
    "• Ein Sicherheits-Snapshot der aktuellen state.db wird vorher angelegt\\n" +
    "• Das Hermes-Gateway startet danach neu\\n\\n" +
    "Restore jetzt starten?");
  if (!proceed) return;
  document.querySelectorAll(".btn-restore").forEach(b => {{ b.disabled = true; }});
  $("jobsec").hidden = false;
  $("jobtarget").textContent = name;
  $("jobstate").textContent = "läuft…";
  $("jobstate").className = "";
  $("console").textContent = "";
  let r, j;
  try {{
    r = await fetch("/api/restore", {{
      method: "POST",
      headers: {{ "Content-Type": "application/json" }},
      body: JSON.stringify({{ file: name }})
    }});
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
  timer = setInterval(poll, 1000);
  poll();
}}

function appendLine(s) {{
  const c = $("console");
  c.textContent += s + "\\n";
  c.scrollTop = c.scrollHeight;
}}

async function poll() {{
  let j;
  try {{
    j = await (await fetch("/api/job")).json();
  }} catch (e) {{
    return;  // Server gerade kurz weg — nächste Sekunde erneut
  }}
  const c = $("console");
  c.textContent = (j.lines || []).join("\\n");
  c.scrollTop = c.scrollHeight;
  if (j.running) return;
  if (timer) {{ clearInterval(timer); timer = null; }}
  finish(j.ok === true);
}}

function finish(ok) {{
  $("jobstate").textContent = ok ? "✔ abgeschlossen" : "✘ fehlgeschlagen / abgebrochen";
  $("jobstate").className = ok ? "ok" : "bad";
  document.querySelectorAll(".btn-restore").forEach(b => {{ b.disabled = false; }});
}}
</script>
</body>
</html>
"""


def render_html() -> str:
    backups = scan_backups()
    status = load_status()
    sync = load_sync_status()
    mirror = load_mirror_status()
    now = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
    sync_last = sync.get("last_success", "—")
    if sync.get("last_error"):
        sync_last += " (Fehler: " + str(sync["last_error"]) + ")"
    werkbank_size = disk_size(WERKBANK_DIR) if os.path.isdir(WERKBANK_DIR) else "fehlt"
    amethyst_size = disk_size(AMETHYST_DIR) if os.path.isdir(AMETHYST_DIR) else "fehlt"

    n_webui, t_webui = scan_zip_kind("hermes-webui-")
    n_system, t_system = scan_zip_kind("hermes-system-")

    def suite_row(name, src, dst, state, last_ok, dur, prog):
        return f"""<div class="row">
  <div class="row-main">
    <span class="fname">{html.escape(name)}</span>
    <span class="fmeta">{html.escape(src)} → {html.escape(dst)} · Status: {html.escape(str(state))} · Letzter Erfolg: {html.escape(str(last_ok or '—'))} · Dauer: {html.escape(fmt_duration(dur))} · {html.escape(prog)}</span>
  </div>
</div>"""

    main_state = status.get("status", "—")
    main_label = "keine Änderungen (gegengeprüft)" if status.get("skipped") else main_state
    suite_rows = "\n".join([
        suite_row("Hermes-Backup (Haupt)", "~/.hermes",
                  f"Nextcloud/hermes · {len(backups)} auf Platte",
                  main_label, status.get("last_success"),
                  status.get("duration_seconds"), running_text(status)),
        suite_row("WebUI-Backup", "~/hermes-webui",
                  f"Nextcloud/hermes · {n_webui} auf Platte",
                  "success" if n_webui else "idle",
                  t_webui.strftime("%d.%m.%Y %H:%M") if t_webui else "—",
                  None, "—"),
        suite_row("System-Backup", "Units, Skripte, Patches, SSH, Browser",
                  f"Nextcloud/hermes · {n_system} auf Platte",
                  "success" if n_system else "idle",
                  t_system.strftime("%d.%m.%Y %H:%M") if t_system else "—",
                  None, "—"),
        suite_row("Nextcloud-Sync (9 Blöcke)", "Amethyst, Prism, Mailcraft, Steam, Vault, Flatpak, Dokumente, Config",
                  "Nextcloud",
                  sync.get("status", "—"), sync.get("last_success"),
                  sync.get("duration_seconds"), running_text(sync)),
        suite_row("Zweitkopie (2. Platte)", "Nextcloud/hermes",
                  "2. Platte /hermes-backup",
                  mirror.get("status", "—"), mirror.get("last_success"),
                  mirror.get("duration_seconds"), running_text(mirror)),
    ])
    if backups:
        rows = "\n".join(
            f"""<div class="row">
  <div class="row-main">
    <span class="fname">{html.escape(b['file'])}</span>
    <span class="fmeta">{b['mtime'].strftime('%d.%m.%Y %H:%M')} · {human_size(b['size'])}</span>
  </div>
  <button class="btn-restore" data-file="{html.escape(b['file'], quote=True)}"
          onclick="restore(this)">↺ Wiederherstellen</button>
</div>"""
            for b in backups)
    else:
        rows = (f'<p class="empty">Keine Backups gefunden in '
                f'{html.escape(BACKUP_DIR)}</p>')
    return PAGE_TEMPLATE.format(
        now=now,
        count=len(backups),
        last_success=html.escape(str(status.get("last_success", "—"))),
        status=html.escape(str(status.get("status", "—"))),
        max_backups=MAX_BACKUPS,
        sync_last=html.escape(str(sync_last)),
        werkbank_size=html.escape(werkbank_size),
        amethyst_size=html.escape(amethyst_size),
        suite_rows=suite_rows,
        rows=rows,
        port=PORT,
        backup_dir=html.escape(BACKUP_DIR),
    )


def main():
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    server.daemon_threads = True
    print(f"Hermes Backup Web-Dashboard läuft auf http://127.0.0.1:{PORT}/",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()