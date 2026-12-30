#!/usr/bin/env python3
"""Kompletter Dry-Run-Funktionstest der Backup Suite (Stufe 20).

Phase 1 (HTTP, echte API): jeder Endpunkt einzeln mit dry_run=true.
Phase 2 (Dateiebene, Modul-Aufrufe): jede einzelne Datei in den neuesten
ZIPs und in jedem Sync-Ziel einzeln mit dry_run=true pruefen (Mitgliedschaft,
Zielpfad-Auflösung, Ablauf). Es wird NICHTS geschrieben.

Start:  python3 _tools/funktionstest.py [report-pfad]
Server muss auf http://127.0.0.1:8789 laufen (Phase 1).
"""
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
spec = importlib.util.spec_from_file_location("bs", os.path.join(REPO, "scripts", "backup-suite.py"))
m = importlib.util.module_from_spec(spec)
sys.modules["bs"] = m
spec.loader.exec_module(m)

BASE = "http://127.0.0.1:8789"
PROGRESS_FILE = os.path.join(os.path.expanduser("~"),
                             ".backup-suite-funktionstest-progress.json")
REPORT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
    os.path.expanduser("~"), "Werkbank", "kicoding", "projekte Hermes AGent",
    "backup-suite", "stages", "20_funktionstest", "output", "report.md")

results = []          # (name, ok, detail)
failures = []


def write_progress(phase, label, current, total, running=True):
    """Fortschritt atomar in JSON schreiben (28) — Dashboard liest es
    per /api/funktionstest-progress aus."""
    try:
        data = {"phase": phase, "label": label, "current": current,
                "total": total,
                "percent": round(100 * current / total, 1) if total else None,
                "running": running, "updated": time.time(),
                "passed": sum(1 for _, ok, _ in results if ok),
                "failed": len(failures)}
        tmp = PROGRESS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, PROGRESS_FILE)
    except OSError:
        pass


def record(name, ok, detail=""):
    results.append((name, ok, detail))
    if not ok:
        failures.append((name, detail))
    print(("PASS " if ok else "FAIL ") + name + (f" — {detail}" if detail else ""),
          flush=True)


def post(path, payload, timeout=60):
    req = urllib.request.Request(BASE + path, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def wait_job(timeout=300):
    t0 = time.time()
    while time.time() - t0 < timeout:
        with urllib.request.urlopen(BASE + "/api/job", timeout=15) as r:
            st = json.load(r)
        if st.get("done") is not None:
            return st
        time.sleep(0.4)
    return {"done": None, "ok": False, "lines": ["TIMEOUT"]}


def api_test(name, path, payload, expect_fail=False):
    try:
        resp = post(path, payload)
        if isinstance(resp, dict) and resp.get("error"):
            record(name, False, f"HTTP-Fehler: {resp['error']}")
            return
    except Exception as e:
        record(name, False, f"POST-Fehler: {e}")
        return
    st = wait_job()
    if expect_fail:
        record(name, not st.get("ok"), f"Manuell erwartet, Job ok={st.get('ok')}")
    else:
        record(name, bool(st.get("ok")), f"Job ok={st.get('ok')}")
    write_progress("Phase 1", "API-Endpunkte", len(results), None)


def snapshot():
    """Nur restore-relevante Inhalte zählen — Hermes' eigener Laufzeit-
    Churn (Checkpoints, Cache, Logs, Cron-Ausgaben, Curator, L0,
    *-shm) darf den Schreibzugriff-Check nicht verfälschen (28)."""
    snap = {}
    cfg = os.path.join(os.path.expanduser("~"), ".hermes", "config.yaml")
    if os.path.isfile(cfg):
        snap["config.yaml_sha256"] = hashlib.sha256(open(cfg, "rb").read()).hexdigest()
    home_hermes = os.path.join(os.path.expanduser("~"), ".hermes")
    churn_dirs = {"checkpoints", "cache", "logs", "log", "cron",
                  ".curator_backups", ".locks", "bot_relay", "runtime",
                  "pending", "composer-pastes", "installs", "skills"}
    churn_files = {".usage.json", ".curator_ledger.jsonl",
                   ".skills_prompt_snapshot.json", "gateway-connections.json",
                   "gateway_state.json", "processes.json",
                   "spawn-ledger.json", "channel_directory.json",
                   "auth.json", "provider_models_cache.json",
                   "sync_seen.json"}
    count = 0
    for root, dirs, files in os.walk(home_hermes):
        rel = os.path.relpath(root, home_hermes)
        parts = [] if rel == "." else rel.split(os.sep)
        # TencentDB-L0 (conversations/) und Memory-Generation-Logs
        # wachsen laufend durch Capture/Extraktion.
        if parts and parts[0] == "tencentdb" and (
                "conversations" in parts or "memory-generation-logs" in parts):
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if d not in churn_dirs]
        count += sum(1 for f in files
                     if f not in churn_files
                     and not f.endswith(("-shm", "-wal", "-journal", ".lock")))
    snap["hermes_file_count"] = count if os.path.isdir(home_hermes) else -1
    return snap


def main():
    os.makedirs(os.path.dirname(REPORT), exist_ok=True)
    before = snapshot()
    print("=== Phase 1: API-Endpunkte (dry_run) ===", flush=True)

    api_test("Prüfung /api/check", "/api/check", {"dry_run": True})
    api_test("Komplett-Wiederherstellung /api/restore-all", "/api/restore-all", {"dry_run": True})

    newest = {}
    for kind in ("hermes", "webui", "system"):
        items = m.scan_zips(kind)
        newest[kind] = items[0]["path"] if items else None

    if newest["hermes"]:
        api_test("Hermes-Backup /api/restore", "/api/restore",
                 {"file": os.path.basename(newest["hermes"]), "dry_run": True})
    for kind in ("webui", "system"):
        if newest[kind]:
            api_test(f"{kind}-ZIP /api/restore-zip", "/api/restore-zip",
                     {"file": os.path.basename(newest[kind]), "dry_run": True})

    for kind, cats in m.ZIP_CATEGORIES.items():
        if not newest.get(kind):
            continue
        for c in cats:
            api_test(f"ZIP-Kategorie {kind}/{c['title']}", "/api/restore-zip-files",
                     {"file": os.path.basename(newest[kind]), "paths": c["paths"],
                      "dry_run": True})

    for t in m.SYNC_TARGETS:
        api_test(f"Sync-Ziel {t['key']}", "/api/restore-sync",
                 {"target": t["key"], "dry_run": True})

    for cat in m.SYNC_CATEGORIES:
        api_test(f"Sync-Kategorie {cat['key']}", "/api/restore-sync-category",
                 {"category": cat["key"], "dry_run": True})

    prog_keys = [p["key"] for p in m.PROGRAMS] + [p["key"] for p in m.APPIMAGE_PROGRAMS] \
        + list(m.HERMES_PLUGINS) \
        + [f"flatpak-{a['id']}" for a in m.installed_flatpaks()] \
        + [f"dnf-{a['pkg']}" for a in m.dnf_apps()]
    for key in prog_keys:
        # Unsloth ist manuell by design (kein GitHub-Release, Stufe 27):
        # Installieren/Kombiniert melden ehrlich ok=False — kein Fehler.
        manual = key == "appimage-unsloth"
        api_test(f"Installieren {key}", "/api/install-program",
                 {"program": key, "dry_run": True}, expect_fail=manual)
        api_test(f"Daten {key}", "/api/restore-program-data",
                 {"program": key, "dry_run": True})
        api_test(f"Kombiniert {key}", "/api/restore-program",
                 {"program": key, "dry_run": True}, expect_fail=manual)

    if newest["hermes"]:
        api_test("TencentDB komplett", "/api/restore-tencentdb",
                 {"file": os.path.basename(newest["hermes"]), "dry_run": True})

    for t in m.SYNC_TARGETS:
        api_test(f"Backup jetzt {t['key']}", "/api/backup-now",
                 {"target": t["key"], "dry_run": True})
    for key in m.PROGRAM_BACKUP:
        api_test(f"Backup jetzt Programm {key}", "/api/backup-now",
                 {"program": key, "dry_run": True})

    # Einzelpakete (je 3 Beispiele aus den Listen im System-ZIP)
    def first_names(path, n=3):
        if not os.path.isfile(path):
            return []
        out = []
        for line in open(path, encoding="utf-8", errors="ignore"):
            line = line.strip()
            if line and not line.startswith("#") and " " not in line:
                out.append(line)
            if len(out) >= n:
                break
        return out

    for name in first_names(os.path.join(m.NC, "flatpak-list.txt")):
        api_test(f"Paket flatpak {name}", "/api/install-package",
                 {"kind": "flatpak", "name": name, "dry_run": True})
    for name in first_names(os.path.join(m.NC, "dnf-userinstalled.txt")):
        api_test(f"Paket dnf {name}", "/api/install-package",
                 {"kind": "dnf", "name": name, "dry_run": True})

    print("\n=== Phase 2: Dateiebene (Modul, dry_run) ===", flush=True)
    phase2 = {"zip_files": [0, 0], "zip_dst": [0, 0], "sync_files": [0, 0], "sync_dirs": [0, 0]}

    # ZIP-Dateien einzeln
    for kind in ("hermes", "webui", "system"):
        if not newest.get(kind):
            continue
        ok, entries, _ = m.zip_listing(newest[kind])
        if not ok:
            record(f"ZIP-Listing {kind}", False, "ZIP beschädigt")
            continue
        for i, entry in enumerate(entries):
            rel = entry[0]
            try:
                r = m.restore_zip_files(newest[kind], kind, [rel], dry_run=True)
            except Exception as e:
                r = False
                print(f"  EXC {kind} {rel}: {e}", flush=True)
            phase2["zip_files"][0 if r else 1] += 1
            if kind == "system":
                dst = m.system_dest(rel.rstrip("/"))
                if rel.rstrip("/") in ("flatpak-list.txt", "dnf-userinstalled.txt"):
                    good = dst is None
                else:
                    good = dst is not None
                phase2["zip_dst"][0 if good else 1] += 1
                if not good:
                    failures.append((f"ZIP-Dst {rel}", f"system_dest={dst!r}"))
            if (i + 1) % 2000 == 0:
                print(f"  ZIP {kind}: {i + 1}/{len(entries)} geprüft "
                      f"(ok={phase2['zip_files'][0]}, fail={phase2['zip_files'][1]})", flush=True)
                write_progress("Phase 2", f"ZIP {kind}", i + 1, len(entries))
        write_progress("Phase 2", f"ZIP {kind} fertig", len(entries), len(entries))
        record(f"ZIP-Dateien {kind} einzeln", phase2["zip_files"][1] == 0,
               f"{len(entries)} Dateien")

    # Sync-Dateien einzeln
    for t in m.SYNC_TARGETS:
        if t["flags"] == ["SPECIAL"]:
            src = os.path.join(m.NC, "flatpak-data")
            apps = sorted(d for d in os.listdir(src)
                          if os.path.isdir(os.path.join(src, d))) if os.path.isdir(src) else []
            # „Nicht installiert" ist seit Stufe 30 ein ehrlicher
            # Übersprung (Vorbedingung), kein Fehler — nur
            # installierte Apps müssen im Dry-Run durchlaufen.
            try:
                installed = set(subprocess.run(
                    ["flatpak", "list", "--app", "--columns=application"],
                    capture_output=True, text=True, timeout=30).stdout.split())
            except Exception:
                installed = None
            bad, skipped = [], []
            for app in apps:
                if installed is not None and app not in installed:
                    skipped.append(app)
                    continue
                if not m.restore_flatpak_app(app, dry_run=True):
                    bad.append(app)
            phase2["sync_files"][0 if not bad else 1] += len(apps) - len(bad)
            phase2["sync_files"][1] += len(bad)
            record(f"Sync-Apps {t['key']} einzeln", not bad,
                   f"{len(apps)} Apps" + (f", {len(skipped)} nicht installiert (übersprungen)" if skipped else "")
                   + (f", Fehler: {bad[:5]}" if bad else ""))
            continue
        if not os.path.isdir(t["src"]):
            record(f"Sync-Dateien {t['key']}", False, "Quelle fehlt")
            continue
        files, dirs = [], []
        for root, dnames, fnames in os.walk(t["src"]):
            relroot = os.path.relpath(root, t["src"])
            for d in dnames:
                dirs.append(os.path.normpath(os.path.join(relroot, d)) if relroot != "." else d)
            for f in fnames:
                files.append(os.path.normpath(os.path.join(relroot, f)) if relroot != "." else f)
        bad_files, bad_dirs = [], []
        checked = 0
        total_sync = len(files) + len(set(dirs))
        write_progress("Phase 2", f"Sync {t['key']}", 0, total_sync)
        for rel in files:
            if not m.restore_sync_subdirs(t, [rel], dry_run=True):
                bad_files.append(rel)
            checked += 1
            if checked % 2000 == 0:
                write_progress("Phase 2", f"Sync {t['key']}", checked, total_sync)
        phase2["sync_files"][0 if not bad_files else 1] += len(files) - len(bad_files)
        phase2["sync_files"][1] += len(bad_files)
        for d in sorted(set(dirs)):
            if not m.restore_sync_subdirs(t, [d], dry_run=True):
                bad_dirs.append(d)
            checked += 1
            if checked % 2000 == 0:
                write_progress("Phase 2", f"Sync {t['key']}", checked, total_sync)
        phase2["sync_dirs"][0 if not bad_dirs else 1] += len(set(dirs)) - len(bad_dirs)
        phase2["sync_dirs"][1] += len(bad_dirs)
        write_progress("Phase 2", f"Sync {t['key']} fertig", total_sync, total_sync)
        record(f"Sync-Dateien {t['key']} einzeln", not bad_files and not bad_dirs,
               f"{len(files)} Dateien, {len(set(dirs))} Ordner"
               + (f", Fehler Dateien: {bad_files[:5]}" if bad_files else "")
               + (f", Fehler Ordner: {bad_dirs[:5]}" if bad_dirs else ""))

    after = snapshot()
    unchanged = before == after
    record("Keine Schreibzugriffe (Snapshot vor/nachher)", unchanged,
           f"vor={before} nach={after}")

    passed = sum(1 for _, ok, _ in results if ok)
    total = len(results)
    with open(REPORT, "w", encoding="utf-8") as f:
        f.write("# Funktionstest — Report (30.12.2026)\n\n")
        f.write(f"Ergebnis: **{passed}/{total} PASS**, {len(failures)} Fehler.\n\n")
        f.write("## Phase 2 — Dateiebene (Summe)\n\n")
        f.write(f"- ZIP-Dateien einzeln: {phase2['zip_files'][0]} ok / {phase2['zip_files'][1]} Fehler\n")
        f.write(f"- ZIP-Dst-Auflösung (system): {phase2['zip_dst'][0]} ok / {phase2['zip_dst'][1]} Fehler\n")
        f.write(f"- Sync-Dateien einzeln: {phase2['sync_files'][0]} ok / {phase2['sync_files'][1]} Fehler\n")
        f.write(f"- Sync-Ordner einzeln: {phase2['sync_dirs'][0]} ok / {phase2['sync_dirs'][1]} Fehler\n\n")
        f.write("## Fehler\n\n")
        if failures:
            for name, detail in failures[:200]:
                f.write(f"- **{name}** — {detail}\n")
        else:
            f.write("Keine.\n")
        f.write("\n## Einzeltests (Phase 1 + Zusammenfassungen)\n\n")
        for name, ok, detail in results:
            f.write(f"- {'PASS' if ok else 'FAIL'} {name} {detail}\n")
    print(f"\nFERTIG: {passed}/{total} PASS, {len(failures)} Fehler → {REPORT}", flush=True)
    write_progress("Fertig", f"{passed}/{total} PASS", total, total, running=False)
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())