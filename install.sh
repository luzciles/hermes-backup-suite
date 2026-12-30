#!/bin/bash
# install.sh — user-level installation of hermes-backup-suite (no sudo needed)
#
#   ./install.sh          # install/refresh scripts, timers, desktop entry
#
# Idempotent: safe to run repeatedly (e.g. after pulling updates).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "== hermes-backup-suite installer =="

# 1) Scripts -> $HOME
cp -v "$HERE/scripts/hermes-auto-backup.sh"      "$HOME/hermes-auto-backup.sh"
cp -v "$HERE/scripts/hermes-backup-dashboard.py" "$HOME/hermes-backup-dashboard.py"
cp -v "$HERE/scripts/hermes-backup-web.py"       "$HOME/hermes-backup-web.py"
cp -v "$HERE/scripts/hermes-backup-launcher.sh"  "$HOME/hermes-backup-launcher.sh"
cp -v "$HERE/scripts/werkbank-nextcloud-sync.sh" "$HOME/werkbank-nextcloud-sync.sh"
cp -v "$HERE/scripts/kicoding-nextcloud-sync.sh" "$HOME/kicoding-nextcloud-sync.sh"
cp -v "$HERE/scripts/hermes-zip-mirror.sh"       "$HOME/hermes-zip-mirror.sh"
# backup-suite.py liegt bereits im Repo (dieses Skript kopiert nur, wenn
# install.sh aus einem anderen Verzeichnis läuft)
[ "$HERE/scripts/backup-suite.py" -ef "$HOME/Werkbank/hermes-backup-suite/scripts/backup-suite.py" ] \
  || cp -v "$HERE/scripts/backup-suite.py" "$HOME/Werkbank/hermes-backup-suite/scripts/backup-suite.py"
chmod +x "$HOME/hermes-auto-backup.sh" "$HOME/hermes-backup-launcher.sh" "$HOME/werkbank-nextcloud-sync.sh" "$HOME/kicoding-nextcloud-sync.sh" "$HOME/hermes-zip-mirror.sh" "$HOME/Werkbank/hermes-backup-suite/scripts/backup-suite.py"

# 2) Launcher in PATH for the desktop entry
mkdir -p "$HOME/.local/bin"
cp -v "$HERE/scripts/hermes-backup-launcher.sh" "$HOME/.local/bin/hermes-backup-dashboard"
chmod +x "$HOME/.local/bin/hermes-backup-dashboard"

# 3) Desktop entries
mkdir -p "$HOME/.local/share/applications"
cp -v "$HERE/desktop/hermes-backup-dashboard.desktop" "$HOME/.local/share/applications/"
cp -v "$HERE/desktop/backup-suite.desktop" "$HOME/.local/share/applications/"
command -v update-desktop-database >/dev/null 2>&1 \
  && update-desktop-database "$HOME/.local/share/applications" || true

# 4) systemd user timers
mkdir -p "$HOME/.config/systemd/user"
cp -v "$HERE/systemd/"*.service "$HOME/.config/systemd/user/"
cp -v "$HERE/systemd/"*.timer   "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now backup-suite.service             || true
systemctl --user enable --now hermes-backup.timer           || true
systemctl --user enable --now hermes-backup-dashboard.timer || true
systemctl --user enable --now werkbank-nextcloud-sync.timer || true
systemctl --user enable --now hermes-zip-mirror.timer       || true
systemctl --user enable --now kicoding-nextcloud-sync.timer || true

# 5) Start the web dashboard if not already running (idempotent)
"$HOME/.local/bin/hermes-backup-dashboard" >/dev/null 2>&1 || true

echo
echo "Done. 'Hermes Backup Dashboard' and 'Backup Suite' are now in the application menu."
echo "Web dashboard: http://127.0.0.1:8789/"
echo "Timers: systemctl --user status hermes-backup.timer hermes-backup-dashboard.timer"