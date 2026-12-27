#!/usr/bin/env bash
# ==============================================================================
# Omarchy RAM Expander — Installer for Omarchy Linux / Arch Linux / Linux
# Installs app to /opt/omarchy-ram-expander, CLI launchers, Polkit, systemd,
# Desktop Entry (Super+Space), and optional Hyprland floating widget rules.
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="/opt/omarchy-ram-expander"
TARGET_USER="${SUDO_USER:-${USER}}"
TARGET_HOME="$(eval echo "~${TARGET_USER}")"
WITH_OSS=0

for arg in "$@"; do
  if [[ "${arg}" == "--with-oss" ]]; then
    WITH_OSS=1
  fi
done

echo "==> [1/6] Prüfe Abhängigkeiten..."
if ! command -v python3 >/dev/null 2>&1; then
  echo "FEHLER: python3 nicht gefunden."
  exit 1
fi

if ! python3 -c "import tkinter" >/dev/null 2>&1; then
  echo "Hinweis: Python Tkinter fehlt."
  if command -v pacman >/dev/null 2>&1; then
    echo "Installiere tk (ohne pacman -Syu, Omarchy-konform)..."
    sudo pacman -S --needed --noconfirm tk
  elif command -v apt-get >/dev/null 2>&1; then
    sudo apt-get install -y python3-tk
  else
    echo "Bitte installiere python3-tk / tk manuell für die GUI."
  fi
fi

if [[ ${WITH_OSS} -eq 1 ]]; then
  echo "==> Installiere empfohlene Open-Source-Module (earlyoom, btop, criu, zram-generator)..."
  if command -v pacman >/dev/null 2>&1; then
    sudo pacman -S --needed --noconfirm earlyoom btop criu zram-generator || true
  elif command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update && sudo apt-get install -y earlyoom btop criu || true
  fi
fi

echo "==> [2/6] Kopiere Programmdateien nach ${INSTALL_DIR}..."
sudo mkdir -p "${INSTALL_DIR}"
sudo rm -rf "${INSTALL_DIR}/ram_expander"
sudo cp -r "${SCRIPT_DIR}/ram_expander" "${INSTALL_DIR}/"
sudo cp "${SCRIPT_DIR}/main.py" "${INSTALL_DIR}/"
sudo chmod 755 "${INSTALL_DIR}/main.py"

echo "==> [3/6] Installiere CLI-Starter (/usr/local/bin/ram-expander & ram-expander-ctl)..."
sudo tee /usr/local/bin/ram-expander >/dev/null <<'EOF'
#!/usr/bin/env bash
exec env PYTHONPATH=/opt/omarchy-ram-expander python3 -m ram_expander.cli "$@"
EOF
sudo chmod 755 /usr/local/bin/ram-expander

sudo tee /usr/local/bin/ram-expander-ctl >/dev/null <<'EOF'
#!/usr/bin/env bash
exec env PYTHONPATH=/opt/omarchy-ram-expander python3 -m ram_expander.backend "$@"
EOF
sudo chmod 755 /usr/local/bin/ram-expander-ctl

echo "==> [4/6] Installiere Polkit-Regel & systemd Boot-Service..."
sudo install -Dm644 "${SCRIPT_DIR}/packaging/org.omarchy.ram-expander.policy" \
  /usr/share/polkit-1/actions/org.omarchy.ram-expander.policy
sudo install -Dm644 "${SCRIPT_DIR}/packaging/omarchy-ram-expander.service" \
  /etc/systemd/system/omarchy-ram-expander.service
if command -v systemctl >/dev/null 2>&1; then
  sudo systemctl daemon-reload || true
fi

echo "==> [5/6] Installiere Desktop-Starter (erscheint in Super+Space)..."
sudo install -Dm644 "${SCRIPT_DIR}/packaging/omarchy-ram-expander.desktop" \
  /usr/share/applications/omarchy-ram-expander.desktop
if command -v update-desktop-database >/dev/null 2>&1; then
  sudo update-desktop-database /usr/share/applications || true
fi

echo "==> [6/6] Installiere Hyprland-Regel für das Floating-Widget (falls Hyprland vorhanden)..."
HYPR_DIR="${TARGET_HOME}/.config/hypr"
if [[ -d "${HYPR_DIR}" ]]; then
  mkdir -p "${HYPR_DIR}/conf.d"
  cp "${SCRIPT_DIR}/packaging/hyprland-ram-expander.conf" "${HYPR_DIR}/conf.d/ram-expander.conf"
  if [[ -f "${HYPR_DIR}/hyprland.conf" ]] && ! grep -q "ram-expander.conf" "${HYPR_DIR}/hyprland.conf"; then
    printf '\n# Omarchy RAM Expander Floating Widget\nsource = ~/.config/hypr/conf.d/ram-expander.conf\n' >> "${HYPR_DIR}/hyprland.conf"
  fi
  echo "    Hyprland-Regel installiert: ${HYPR_DIR}/conf.d/ram-expander.conf"
else
  echo "    ~/.config/hypr nicht gefunden — Hyprland-Regel übersprungen."
fi

echo ""
echo "========================================================================"
echo "  Installation abgeschlossen!"
echo "========================================================================"
echo "  GUI starten:             ram-expander --gui   (oder Super+Space -> Omarchy RAM Expander)"
echo "  Floating Widget starten: ram-expander --widget"
echo "  Waybar JSON testen:      ram-expander --waybar"
echo "  Waybar-Snippet:          ${SCRIPT_DIR}/packaging/waybar-module.jsonc"
echo "========================================================================"
