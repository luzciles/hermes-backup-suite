# hermes-backup-suite

**Hourly full backups for Hermes Agent + TencentDB memory — with a one-click restore dashboard.**

Built for a single-user Linux desktop where the entire AI setup (agent config, sessions, skills, memories, the TencentDB memory database, the local web UI) lives inside the home directory. If the machine dies, the hourly backups synced to Nextcloud are the only rescue — this suite keeps them honest, current, verifiable and restorable.

## What it does

| Component | Responsibility |
|---|---|
| `scripts/hermes-auto-backup.sh` | Hourly full backup (`hermes backup -o …zip`), rename to `hermes-backup-DD.MM.YYYY_HH:MM.zip`, ZIP integrity check, rotation (keep newest 14), desktop notification, status JSON |
| `scripts/hermes-backup-dashboard.py` | Every 5 minutes: re-scans the backup directory **from disk** and regenerates a static HTML overview (no phantom entries possible) |
| `scripts/backup-suite.py` | **Backup Suite**: standalone (stdlib only) app on `127.0.0.1:8789` — accordion view per backup type, detail views, check + restore-all without Hermes, desktop notifications. Supersedes `hermes-backup-web.py` |
| `scripts/hermes-backup-web.py` | Legacy web dashboard on `127.0.0.1:8789` (superseded by `backup-suite.py`; kept for reference) |
| `scripts/hermes-backup-launcher.sh` | Idempotent launcher for the start-menu entry: starts the web server only if it isn't running, then opens the browser |
| `systemd/*.service`, `*.timer` | User timers: hourly backup + hourly Amethyst/Prism/Mailcraft/Steam/Obsidian-Vault/Flatpak/Dokumente/Config/AppImages Nextcloud sync + hourly 2nd-disk mirror of hermes zips (all with change detection — skipped when nothing changed), 5-minute static dashboard refresh (Werkbank via Nextcloud client) |
| `desktop/hermes-backup-dashboard.desktop` | Start-menu entry "Hermes Backup Dashboard" |
| `install.sh` | One-shot user-level installation (no sudo needed) |

## Design principles

- **Disk is the truth.** Neither the status JSON nor the dashboard may ever show a backup that is not physically present in the sync folder. The backup list is rebuilt from a real directory scan on every run, and the web dashboard scans the disk itself. Manually deleted or externally removed ZIPs simply disappear from all views.
- **Integrity before trust.** Every freshly created ZIP passes a central-directory check (`unzip -l`) before it is announced as successful; corrupt ZIPs raise an error status and a desktop notification instead of a green checkmark.
- **Restore with a safety net.** Before any restore, the current `~/.hermes/state.db` is copied to `~/.hermes/pre-restore-snapshots/`, so even a bad backup can be rolled back. Restore filename input is strictly validated against the backup naming pattern (no path injection), and the ZIP is re-checked before import.
- **Local only.** The web server binds to `127.0.0.1` exclusively — nothing is exposed to the network, which is also why it needs no authentication.
- **Fail loud.** Backup failures, corrupt ZIPs and restore errors are logged to `~/.hermes-backup-cron.log` and surfaced as desktop notifications and error states.

## Restore

**Via dashboard (recommended):** start menu → *Hermes Backup Dashboard* → **↺ Wiederherstellen** next to the desired backup. A confirmation dialog lists exactly what will happen; the live job log shows the snapshot, import and gateway restart as they run.

**Via CLI (new machine / total loss):** see [`docs/WIEDERHERSTELLUNG.md`](docs/WIEDERHERSTELLUNG.md) — the full disaster-recovery guide (German) covers installing Hermes fresh, importing a backup, reinstalling the TencentDB gateway code and re-enabling the timers.

```bash
hermes import "/path/to/hermes-backup-DD.MM.YYYY_HH:MM.zip" --force
hermes gateway restart
```

## Installation

```bash
git clone https://github.com/luzciles/hermes-backup-suite.git
cd hermes-backup-suite
./install.sh
```

The installer copies the scripts to `$HOME`, registers the launcher in `~/.local/bin`, installs the desktop entry and enables the systemd user timers. Requirements: `hermes` CLI on `PATH`, `python3`, `unzip`, `notify-send`, a GNOME-ish desktop for notifications, and a Nextcloud-synced backup folder (`~/Nextcloud Luzcile/hermes` by default — adjust `BACKUP_DIR` in the scripts if needed).

## Repository layout

```
hermes-backup-suite/
├── scripts/
│   ├── hermes-auto-backup.sh        # hourly backup + rotation + status
│   ├── hermes-backup-dashboard.py   # static HTML refresh (5 min timer)
│   ├── backup-suite.py              # Backup Suite app (accordion, check, restore-all, no Hermes)
│   ├── hermes-backup-web.py         # legacy live dashboard (superseded by backup-suite.py)
│   ├── hermes-backup-launcher.sh    # start-menu launcher
│   ├── werkbank-nextcloud-sync.sh   # hourly Amethyst/Prism/Mailcraft/Steam/Obsidian-Vault/Flatpak/Dokumente/Config/AppImages sync (change-checked; Werkbank via Nextcloud-Client)
│   └── hermes-zip-mirror.sh         # hourly 2nd-disk mirror of hermes zips (only when new zips appeared)
├── systemd/                         # user services + timers
├── desktop/                         # .desktop start-menu entry
├── docs/
│   └── WIEDERHERSTELLUNG.md         # full disaster-recovery guide
├── .github/workflows/lint.yml       # bash -n, py_compile, desktop-file-validate
└── install.sh
```

## Honest scope

- Single user, single machine, German UI strings in the dashboard.
- Backups cover what `hermes backup` includes (agent home incl. TencentDB data); the gateway **code** is not part of the ZIP and must be reinstalled separately after a total loss (documented in `docs/WIEDERHERSTELLUNG.md`).
- Rotation keeps 14 versions (~2 days of hourly backups). Longer history is a Nextcloud-side concern (versioning), not a script concern.
- The static HTML dashboard and the web dashboard coexist: the static file remains useful when the machine is down and only the Nextcloud folder is reachable.

## License

MIT — see [LICENSE](LICENSE).