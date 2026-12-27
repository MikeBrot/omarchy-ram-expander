# Omarchy RAM Expander (SSD · USB · zRAM + Widget)

Eigenständiges Linux-Programm & Desktop-/Statusbar-Widget (optimiert für **Omarchy Linux 4.6 / Arch Linux + Hyprland**), mit dem du den System-RAM flexibel über **zRAM-Kompression**, **Btrfs-sichere SSD-Swapfiles** und **USB-Speicher** erweitern kannst.

## Funktionen

- **SSD-RAM-Erweiterung (Btrfs-sicher für Omarchy & Snapper):**
  - Erkennt Btrfs automatisch und erstellt ein eigenes NOCOW-Subvolume (`/swap`) via `btrfs filesystem mkswapfile` (mit `chattr +C`-Fallback), sodass Snapper-Snapshots niemals blockiert werden.
  - Unterstützt auch `ext4`, `xfs`, `f2fs` und freie Größenwahl (1–32+ GiB) mit Priorität (Standard: `50`).
- **USB-Stick / externe Festplatte als erweiterbarer RAM:**
  - Automatische Erkennung eingehängter USB-Laufwerke via `lsblk`.
  - Niedrigere Priorität (Standard: `10`), damit zRAM & SSD immer zuerst genutzt werden.
  - **Sicheres Auswerfen (`⏏ USB sicher auswerfen`)**: Führt `swapoff`, `sync`, Löschen des Swapfiles und `umount` durch, bevor du den Stick abziehst.
- **zRAM-Kompression (Stufe 1, höchste Geschwindigkeit):**
  - Aktiviert/konfiguriert komprimierten RAM (`zstd`, `lz4`, `lzo-rle`) mit höchster Priorität (`100`) und Live-Anzeige der Kompressionsrate.
- **Kernel VM-Tuning & Boot-Auto-Start:**
  - Presets (*Ausgewogen*, *zRAM Turbo*, *Low-RAM Surface Pro 4*, *SSD-schonend*) + Live-Steuerung für `vm.swappiness`, `vm.vfs_cache_pressure` und `vm.page-cluster`.
  - Optionaler `systemd`-Service (`omarchy-ram-expander.service`), der SSD-Swap, zRAM und Tuning beim Booten automatisch wiederherstellt (USB bleibt bewusst Hot-Plug-sicher).
- **RAM-Manager (Fenster-Ruhemodus & Snapshot-Container):**
  - Ein- und ausschaltbare Funktion (`RAM-Manager EIN/AUS`).
  - Per Klick auf das **RAM-Baustein-Symbol** (in der GUI, im Floating-Widget oder per Hyprland-Hotkey `Super + Shift + R`) wird ein laufendes Fenster pausiert (`SIGSTOP`), sein RAM gezielt ausgelagert (`cgroup memory.reclaim`), das Fenster ausgeblendet (`special:ram_frozen`) und ein **Snapshot-Container (`.ramcontainer.tar.gz`)** gespeichert.
  - Durch nochmaliges Drücken auf das RAM-Baustein-Symbol wird die Anwendung nahtlos zurück in ihr ursprüngliches Fenster geladen und läuft weiter.
- **Integrierter Laufzeit- & Taskmanager:**
  - Live-Anzeige von System-Laufzeit (Uptime), Load-Average (1m/5m/15m), CPU-Kernen und aktiven Tasks.
  - Durchsuchbare & sortierbare Prozessliste mit **PID, Prozess, Benutzer, CPU %, RAM (RSS), Swap (`VmSwap` im erweiterten RAM), Laufzeit, Nice-Wert und Status**.
  - Prozess-Steuerung direkt aus der App: **Beenden (`SIGTERM`)**, **Sofort beenden (`SIGKILL`)**, **Pausieren (`SIGSTOP`) / Fortsetzen (`SIGCONT`)**, **Priorität (`Nice -5 / 0 / +10`)** sowie **Linux-Caches leeren (`drop_caches`)**.
- **2 Widget-Modi für Omarchy / Hyprland:**
  - **Floating Desktop-Widget (`ram-expander --widget`)**: Kompaktes Always-on-Top-Widget mit Live-RAM/Swap-Balken, Schnellzugriff auf Manager, Container (`󰍛 Container`), Taskmanager (`⏱ Tasks`) und USB-Auswurf.
  - **Waybar / Quickshell Statusbar-Modul (`ram-expander --waybar`)**: Liefert Live-JSON mit effektivem Gesamt-RAM (`󰍛 6.4/12.0G (+4.0G)`) und Detail-Tooltip.

- **Open-Source Freeze-Schutz & Monitoring (`v1.1.0`):**
  - **earlyoom & systemd-oomd**: Ein-Klick-Aktivierung gegen System-Hänger bei vollem RAM inkl. Schutz für Hyprland/systemd/PipeWire.
  - **Linux PSI Memory Pressure** (`/proc/pressure/memory`) live im Taskmanager.
  - **PSS-Gruppierung pro Programm (wie `ps_mem`)**: Zeigt den echten physischen RAM + Swap gruppiert pro App (z. B. `firefox (12×)`).
  - **CRIU-Checkpoint-Backend** (`ram-expander-ctl criu-dump` / `criu-restore`) & **`📊 btop`-Schnellstart** direkt aus dem Taskmanager.

## Installation auf Omarchy Linux

```bash
git clone https://github.com/MikeBrot/omarchy-ram-expander.git
cd omarchy-ram-expander
./install.sh --with-oss
```

*(Ohne `--with-oss` wird nur die App installiert; mit `--with-oss` werden zusätzlich `earlyoom`, `btop`, `criu` und `zram-generator` Omarchy-konform via `pacman -S --needed` eingerichtet.)*

Danach direkt startbar über:
- **Omarchy Launcher (`Super + Space`)** → `Omarchy RAM Expander`
- **GUI:** `ram-expander --gui`
- **Direkt im RAM-Manager (Container):** `ram-expander --ram-manager`
- **Aktives Fenster per Hotkey einfrieren / wecken:** `Super + Shift + R` (`ram-expander --toggle-active-window`)
- **Direkt im Taskmanager öffnen:** `ram-expander --tasks`
- **Floating Desktop-Widget:** `ram-expander --widget`
- **Waybar-Test:** `ram-expander --waybar`

## Tests ausführen

```bash
python3 main.py --check
pytest -v
```
