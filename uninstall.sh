#!/usr/bin/env bash
# ==============================================================================
# Omarchy RAM Expander — Uninstaller
# ==============================================================================

set -euo pipefail

echo "==> Deaktiviere systemd-Service (falls aktiv)..."
if command -v systemctl >/dev/null 2>&1; then
  sudo systemctl disable omarchy-ram-expander.service 2>/dev/null || true
fi

echo "==> Entferne installierte Dateien..."
sudo rm -rf /opt/omarchy-ram-expander
sudo rm -f /usr/local/bin/ram-expander /usr/local/bin/ram-expander-ctl
sudo rm -f /usr/share/polkit-1/actions/org.omarchy.ram-expander.policy
sudo rm -f /etc/systemd/system/omarchy-ram-expander.service
sudo rm -f /usr/share/applications/omarchy-ram-expander.desktop

if command -v systemctl >/dev/null 2>&1; then
  sudo systemctl daemon-reload || true
fi

echo "Omarchy RAM Expander wurde entfernt. (Aktive Swapfiles wurden aus Sicherheitsgründen nicht gelöscht.)"
